"""Run external tools at the lowest priority, and stop them promptly on request.

Every external program (ffsubsync, mkvmerge, mkvextract, ffprobe) runs through
run(). Each tool leads its own process group, so a timeout or a stop request
kills it together with anything it started (ffsubsync runs ffmpeg, for one).
Home Assistant kills the app 10 seconds after asking it to stop, so a stop
can't wait for a remux that takes an hour; callers roll back what the killed
tool was writing instead, which leaves every file as it was.
"""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import signal
import subprocess
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from types import FrameType

log = logging.getLogger("bellyfin")

# Lowest CPU and IO priority, so playback on the same machine comes first.
PRIORITY_PREFIX = [
    *(["nice", "-n", "19"] if shutil.which("nice") else []),
    *(["ionice", "-c", "3"] if shutil.which("ionice") else []),
]


class StopFlag:
    """Set once a stop was requested.

    Like threading.Event, but without its locks: the signal handler sets it in
    the main thread, which may be holding such a lock at that moment.
    """

    def __init__(self) -> None:
        self._set = False

    def set(self) -> None:
        self._set = True

    def clear(self) -> None:
        self._set = False

    def is_set(self) -> bool:
        return self._set


STOP = StopFlag()
_running: subprocess.Popen[str] | None = None


class Stopped(BaseException):
    """A stop was requested while a tool ran, and the tool was killed.

    A BaseException, like KeyboardInterrupt, so the per-file error handling
    (except Exception) doesn't count a stop as a failure of that file.
    """


def request_stop(signum: int, _frame: FrameType | None) -> None:
    """Signal handler: kill the running tool and start no new work."""
    STOP.set()
    log.warning(
        "Received signal %s; stopping (the file being worked on is left unchanged)",
        signum,
    )
    if _running is not None:
        _kill(_running)


def _kill(proc: subprocess.Popen[str]) -> None:
    """Kill the tool and everything it started: it leads its own process group."""
    if proc.returncode is None:
        with suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGKILL)


def run(
    cmd: list[str],
    *,
    timeout: float,
    cwd: Path | None = None,
    env: Mapping[str, str] | None = None,
    merge_stderr: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Run cmd at the lowest priority and wait for it, like subprocess.run.

    Raises subprocess.TimeoutExpired after timeout seconds, and Stopped if a
    stop is requested before or while the tool runs; in both cases the tool and
    every process it started are killed first.
    """
    global _running
    if STOP.is_set():
        raise Stopped
    full = PRIORITY_PREFIX + cmd
    log.debug("Running: %s", shlex.join(full))
    with subprocess.Popen(
        full,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
        text=True,
        errors="replace",
        start_new_session=True,
    ) as proc:
        _running = proc
        try:
            if STOP.is_set():  # requested while the tool was starting
                _kill(proc)
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                _kill(proc)
                proc.communicate()
                raise
        finally:
            _running = None
    if STOP.is_set():
        raise Stopped
    return subprocess.CompletedProcess(full, proc.returncode, stdout, stderr)
