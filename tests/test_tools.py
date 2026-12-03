"""Tests for running external tools and stopping them promptly.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

import signal
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bellyfin"))
import tools  # after sys.path setup

# A tool that starts a child of its own, as ffsubsync starts ffmpeg. The child
# keeps the output pipe open, so waiting for output only ends once both are gone.
TOOL_WITH_CHILD = ["sh", "-c", "sleep 30 & sleep 30"]


class RunTest(unittest.TestCase):
    def setUp(self):
        self.addCleanup(tools.STOP.clear)

    def test_output_and_exit_code(self):
        proc = tools.run(["sh", "-c", "echo out; echo err >&2; exit 3"], timeout=10)
        self.assertEqual(
            (proc.returncode, proc.stdout, proc.stderr), (3, "out\n", "err\n")
        )
        merged = tools.run(
            ["sh", "-c", "echo out; echo err >&2"], timeout=10, merge_stderr=True
        )
        self.assertEqual(sorted(merged.stdout.splitlines()), ["err", "out"])

    def test_timeout_kills_the_tool_and_its_children(self):
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            tools.run(TOOL_WITH_CHILD, timeout=0.5)
        self.assertLess(time.monotonic() - started, 10)

    def test_stop_kills_the_running_tool(self):
        timer = threading.Timer(0.5, tools.request_stop, (signal.SIGTERM, None))
        timer.start()
        self.addCleanup(timer.cancel)
        started = time.monotonic()
        with self.assertRaises(tools.Stopped), self.assertLogs("bellyfin", "WARNING"):
            tools.run(TOOL_WITH_CHILD, timeout=60)
        self.assertLess(time.monotonic() - started, 10)

    def test_nothing_starts_after_a_stop(self):
        tools.STOP.set()
        with self.assertRaises(tools.Stopped):
            tools.run(["true"], timeout=10)


if __name__ == "__main__":
    unittest.main()
