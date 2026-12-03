#!/usr/bin/env python3
"""End-to-end check with the real ffsubsync, ffmpeg and espeak-ng.

Builds a short video with spoken lines at known times, writes subtitles that
appear EARLY by --shift seconds, runs bellyfin.py on it and checks the result.

    python3 tests/e2e.py [--shift 3.0]
"""

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
# Tools this test runs, and how to install each.
TOOLS = {
    "ffmpeg": "brew install ffmpeg  /  apt install ffmpeg",
    "ffprobe": "brew install ffmpeg  /  apt install ffmpeg",
    "espeak-ng": "brew install espeak-ng  /  apt install espeak-ng",
    "ffsubsync": "pip install -r requirements-dev.txt",
}
STEP_TIMEOUT = 120  # seconds; each step to build the video takes under a second
BELLYFIN_TIMEOUT = 600  # seconds; a run on the short test video takes under a minute
LINES = [
    "The tractor stood quietly in the morning fog.",
    "Nobody knew where the old farmer had gone.",
    "We should check the barn before it gets dark.",
    "There are footprints leading down to the river.",
    "I heard something moving behind the hay bales.",
    "Bring the lantern and stay close to me.",
    "The soil here smells like rain and iron.",
    "Look, the gate has been left wide open.",
    "Someone wanted us to find this place.",
    "Let us go home and tell the others.",
    "Tomorrow we will come back with more light.",
    "Until then, keep this between the two of us.",
]


def check(ok, message):
    """Fail the end-to-end test (unlike assert, this also works under python -O)."""
    if not ok:
        sys.exit(f"E2E FAILED: {message}")


def check_tools():
    """Exit with one line per missing tool, before any work starts."""
    missing = [
        f"  - {tool} not found; install it with: {how}"
        for tool, how in TOOLS.items()
        if shutil.which(tool) is None
    ]
    if missing:
        sys.exit("E2E can't run:\n" + "\n".join(missing))


def progress(message):
    print(message, flush=True)


def sh(*cmd):
    """Run one step to build the test video; exit clearly if it fails or hangs."""
    args = [str(c) for c in cmd]
    return_output = args[0] == "ffprobe"
    try:
        proc = subprocess.run(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if return_output else subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=STEP_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        sys.exit(
            f"E2E FAILED: this step ran over {STEP_TIMEOUT} s and was stopped:\n"
            f"  {shlex.join(args)}"
        )
    check(
        proc.returncode == 0,
        f"this step exited with {proc.returncode}:\n  {shlex.join(args)}\n"
        + proc.stderr.strip()[-1000:],
    )
    return proc.stdout


def duration(path):
    return float(
        sh(
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "csv=p=0",
            path,
        )
    )


def run_bellyfin(env):
    """Run the app once, as a start with "run on start" does; returns its log."""
    try:
        proc = subprocess.run(
            [sys.executable, str(ROOT / "bellyfin" / "bellyfin.py")],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=BELLYFIN_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        sys.exit(f"E2E FAILED: bellyfin.py ran over {BELLYFIN_TIMEOUT} s")
    log = proc.stdout + proc.stderr
    check(proc.returncode == 0, f"bellyfin.py exited with {proc.returncode}:\n{log}")
    return log


def ts(t):
    t = max(t, 0)
    h, rem = divmod(t, 3600)
    m, s = divmod(rem, 60)
    return f"{int(h):02}:{int(m):02}:{s:06.3f}".replace(".", ",")


def first_start(srt_text):
    m = re.search(r"(\d\d):(\d\d):(\d\d),(\d\d\d) -->", srt_text)
    if m is None:
        raise ValueError("subtitle has no cue timestamp")
    h, mi, s, ms = map(int, m.groups())
    return h * 3600 + mi * 60 + s + ms / 1000


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--shift", type=float, default=3.0, help="seconds the subs appear too early"
    )
    ap.add_argument(
        "--messy",
        action="store_true",
        help="use untidy names, then check they were tidied",
    )
    args = ap.parse_args()
    check_tools()
    started = time.monotonic()

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        media = tmp / "media" / "Test Film (2026)"
        media.mkdir(parents=True)
        progress(f"Building a test video with {len(LINES)} spoken lines…")
        cues, t = [], 8.0  # speech starts at 8 s
        concat = tmp / "concat.txt"
        with concat.open("w") as c:
            silence = tmp / "lead.wav"
            sh(
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                # A noise floor ~80 dB down rather than digital silence: ffmpeg
                # 9.1's AAC encoder never finishes 16 kHz audio that starts
                # with digital silence. Speech detection ignores noise this low.
                "anoisesrc=r=16000:a=0.0001:seed=1",
                "-t",
                str(t),
                silence,
            )
            c.write(f"file '{silence}'\n")
            for i, line in enumerate(LINES):
                wav = tmp / f"l{i}.wav"
                sh("espeak-ng", "-s", "150", "-w", str(wav), line)
                wav16 = tmp / f"l{i}_16.wav"
                sh("ffmpeg", "-y", "-i", wav, "-ar", "16000", "-ac", "1", wav16)
                d = duration(wav16)
                cues.append((t, t + d, line))
                gap = 1.5 + (i % 4) * 0.9  # uneven gaps make the alignment unambiguous
                pad = tmp / f"g{i}.wav"
                sh(
                    "ffmpeg",
                    "-y",
                    "-f",
                    "lavfi",
                    "-i",
                    "anullsrc=r=16000:cl=mono",
                    "-t",
                    str(gap),
                    pad,
                )
                c.write(f"file '{wav16}'\nfile '{pad}'\n")
                t += d + gap
        audio = tmp / "audio.wav"
        sh(
            "ffmpeg",
            "-y",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            concat,
            "-c",
            "copy",
            audio,
        )
        video = media / (
            "Test Film [2026]dvdrip.mp4" if args.messy else "Test Film (2026).mp4"
        )
        sh(
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c=black:s=320x180:d={t}:r=10",
            "-i",
            audio,
            "-shortest",
            "-c:v",
            "libx264",
            "-preset",
            "ultrafast",
            "-c:a",
            "aac",
            video,
        )

        srt = media / (
            "Test Film[2026][Subs][English].srt"
            if args.messy
            else "Test Film (2026).en.srt"
        )
        srt.write_text(
            "".join(
                f"{i}\n{ts(a - args.shift)} --> {ts(b - args.shift)}\n{text}\n\n"
                for i, (a, b, text) in enumerate(cues, 1)
            )
        )
        early = first_start(srt.read_text())

        options = tmp / "options.json"
        options.write_text(
            json.dumps(
                {
                    "schedule": {"times": [], "run_on_start": True, "dry_run": False},
                    "library": {"media_paths": [str(tmp / "media")]},
                    "file_renaming": {"enabled": args.messy},
                    # The test video has no framerate mismatch, but on a clip
                    # this short ffsubsync can score a 23.976/24 correction
                    # (×0.999) as a better fit; the test checks the offset only.
                    "subtitle_sync": {"extra_args": "--no-fix-framerate"},
                }
            )
        )
        env = dict(
            os.environ,
            BELLYFIN_OPTIONS_FILE=str(options),
            BELLYFIN_STATE_FILE=str(tmp / "state.json"),
            BELLYFIN_UNDO_FILE=str(tmp / "config" / "undo-renames.sh"),
            BELLYFIN_HISTORY_FILE=str(tmp / "config" / "run-history.log"),
        )
        progress("Running Bellyfin…")
        print(run_bellyfin(env))

        if args.messy:
            check((media / "Test Film (2026).mp4").is_file(), "video was not renamed")
            srt = media / "Test Film (2026).srt"
            check(srt.is_file(), "subtitle was not renamed")
            print((tmp / "config" / "undo-renames.sh").read_text())
        fixed = first_start(srt.read_text())
        moved = fixed - early
        print(
            f"first cue: {early:.2f}s -> {fixed:.2f}s (moved {moved:+.2f}s, expected {args.shift:+.2f}s, "
            f"true start {cues[0][0]:.2f}s)"
        )
        backup = media / (srt.name + ".orig")
        if args.shift:
            check(backup.is_file(), "backup missing")
        else:
            check(not backup.exists(), "in-sync file should be left alone")
        check(
            abs(moved - args.shift) < 0.25,
            "subtitle was not shifted by the expected amount",
        )

        progress("Running Bellyfin again (it should skip the file it synced)…")
        check(
            "1 subtitles already handled" in run_bellyfin(env),
            "second run should skip the synced file",
        )
        print((tmp / "config" / "run-history.log").read_text())
        print(f"E2E OK in {time.monotonic() - started:.0f} s")


if __name__ == "__main__":
    main()
