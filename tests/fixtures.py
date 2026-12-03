"""Test fixtures: a temporary media library to run Bellyfin on, and tiny MKV
files with image-based subtitle tracks.

PGS has no encoder in ffmpeg, so a minimal valid .sup is written by hand
(one display set showing a small block, one clearing it). ffmpeg converts that
bitmap subtitle to VobSub and DVB, and mkvmerge muxes everything together.
"""

from __future__ import annotations

import json
import shutil
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

import bellyfin
from options import DEFAULTS
from renaming import Renaming

TOOLS = ("ffmpeg", "mkvmerge", "mkvextract")


class LibraryCase(unittest.TestCase):
    """A temporary media folder, state file and config folder for test runs."""

    def setUp(self) -> None:
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.media = self.base / "media"
        self.media.mkdir()
        self.state = self.base / "state.json"
        self.undo_file = self.base / "config" / "undo-renames.sh"
        self.history_file = self.base / "config" / "run-history.log"
        self.options = dict(DEFAULTS, media_paths=[str(self.media)], dry_run=False)
        # The app's features, in the app's order, with the undo script in here.
        self.features = tuple(
            Renaming(self.undo_file) if isinstance(f, Renaming) else f
            for f in bellyfin.FEATURES
        )

    def run_once(self, **overrides: Any) -> dict[str, int]:
        return bellyfin.Run(
            dict(self.options, **overrides),
            self.features,
            state_path=self.state,
            history_file=self.history_file,
        ).execute()


def tools_available() -> bool:
    return all(shutil.which(t) for t in TOOLS)


def _segment(kind: int, pts: int, payload: bytes) -> bytes:
    return b"PG" + struct.pack(">IIBH", pts, 0, kind, len(payload)) + payload


def write_pgs(
    path: Path,
    start_s: float = 1.0,
    end_s: float = 3.0,
    width: int = 320,
    height: int = 180,
) -> None:
    """Write a minimal two-display-set PGS (.sup) file."""
    obj_w, obj_h = 32, 8
    rle = b"".join(b"\x01" * obj_w + b"\x00\x00" for _ in range(obj_h))  # colour 1, EOL
    out = bytearray()
    for pts, show in ((int(start_s * 90000), True), (int(end_s * 90000), False)):
        n_objects = 1 if show else 0
        pcs = struct.pack(
            ">HHBHBBBB",
            width,
            height,
            0x10,
            1 if show else 2,
            0x80 if show else 0x00,
            0,
            0,
            n_objects,
        )
        if show:
            pcs += struct.pack(">HBBHH", 0, 0, 0, 10, 10)
        out += _segment(0x16, pts, pcs)
        out += _segment(0x17, pts, struct.pack(">BBHHHH", 1, 0, 10, 10, obj_w, obj_h))
        if show:
            pds = struct.pack(">BB", 0, 0) + struct.pack(
                ">BBBBB", 1, 235, 128, 128, 255
            )
            out += _segment(0x14, pts, pds)
            data = struct.pack(">HH", obj_w, obj_h) + rle
            ods = struct.pack(">HBB", 0, 0, 0xC0) + len(data).to_bytes(3, "big") + data
            out += _segment(0x15, pts, ods)
        out += _segment(0x80, pts, b"")
    path.write_bytes(bytes(out))


def run(*cmd: object, ok: tuple[int, ...] = (0,)) -> None:
    proc = subprocess.run(
        [str(c) for c in cmd],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        check=False,  # ok lists the exit codes that count as success
    )
    if proc.returncode not in ok:
        raise RuntimeError(
            f"{cmd[0]} failed ({proc.returncode}): {proc.stderr.decode()[-500:]}"
        )


def make_mkv(
    path: Path, work: Path, subs: list[dict[str, Any]], seconds: int = 5
) -> Path:
    """Build an MKV with video, audio and the requested subtitle tracks.

    subs: dicts with kind ("pgs", "vobsub", "srt"), language, and
    optional forced (bool), name (str), default (bool).
    (ffmpeg's DVB output lacks headers mkvmerge accepts; see make_dvb_mkv.)
    """
    work.mkdir(parents=True, exist_ok=True)
    base = work / "base.mkv"
    run(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=black:s=320x180:d={seconds}:r=10",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=440:duration={seconds}",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:a",
        "aac",
        "-shortest",
        base,
    )
    sup = work / "src.sup"
    write_pgs(sup)
    args = ["mkvmerge", "-q", "-o", path, base]
    for i, t in enumerate(subs):
        kind = t["kind"]
        if kind == "pgs":
            src = sup
        elif kind == "srt":
            src = work / f"t{i}.srt"
            src.write_text("1\n00:00:01,000 --> 00:00:02,000\nhello\n\n")
        else:
            src = work / f"t{i}.mkv"
            # -fix_sub_duration: without it the bitmap events get a ~136-year duration
            run("ffmpeg", "-y", "-fix_sub_duration", "-i", sup, "-c:s", "dvdsub", src)
        args += ["--language", f"0:{t['language']}"]
        if t.get("forced"):
            args += ["--forced-display-flag", "0:yes"]
        if t.get("name"):
            args += ["--track-name", f"0:{t['name']}"]
        args += ["--default-track-flag", f"0:{'yes' if t.get('default') else 'no'}"]
        args.append(src)
    run(*args, ok=(0, 1))  # 1 = warnings
    return path


def make_dvb_mkv(path: Path, work: Path, seconds: int = 5) -> Path:
    """An MKV (muxed by ffmpeg) whose DVB subtitle track mkvmerge can't read."""
    work.mkdir(parents=True, exist_ok=True)
    path.parent.mkdir(parents=True, exist_ok=True)
    sup = work / "src.sup"
    write_pgs(sup)
    run(
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"color=c=black:s=320x180:d={seconds}:r=10",
        "-fix_sub_duration",
        "-i",
        sup,
        "-map",
        "0",
        "-map",
        "1",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-c:s",
        "dvbsub",
        "-t",
        str(seconds),
        path,
    )
    return path


def tracks(path: Path) -> list[dict[str, Any]]:
    info = json.loads(subprocess.check_output(["mkvmerge", "-J", str(path)]))
    return info["tracks"]
