#!/usr/bin/env python3
"""Bellyfin: keeps a Jellyfin media library tidy.

The app stays running and starts a run at the configured daily times (and once
on start, if enabled). Each run walks the media paths folder by folder and hands
every folder to each enabled feature in turn (FEATURES, in this order):

1. renaming.py         tidies file names ("Title (Year).ext", matching subtitles
                       and sidecar files),
2. image_subtitles.py  removes image-based subtitle tracks from MKVs after
                       saving them,
3. subtitle_sync.py    aligns external subtitles to the audio with ffsubsync.

This module only coordinates: it starts runs on schedule, walks the library
(library.py), gives the features what they share (Run), and logs the summary
(summary.py). Progress is kept in a state file (state.py), so an interrupted run
resumes where it stopped and files that were already handled are skipped on
later runs. One global dry_run switch makes every feature only log what it
would do.
"""

from __future__ import annotations

import sys

# Checked before the other imports, some of which need newer Python features.
# (ruff assumes 3.12 already; this is for running the app on an older Python.)
if sys.version_info < (3, 12):  # noqa: UP036
    sys.exit(
        "Bellyfin can't start: it needs Python 3.12 or newer, "
        f"but this is Python {sys.version.split()[0]}."
    )

import logging
import os
import shutil
import signal
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime, timedelta
from fnmatch import fnmatch
from json import JSONDecodeError
from pathlib import Path
from typing import Any, Protocol

import tools
from image_subtitles import ImageSubtitles
from library import Folder, rel, walk
from options import load_options
from renaming import Renaming
from state import STATE_FILE, load_state
from subtitle_sync import SubtitleSync
from summary import HISTORY_FILE, SummaryRow, summary_lines, write_history

log = logging.getLogger("bellyfin")

VERSION = os.environ.get("BELLYFIN_VERSION", "dev")


class Feature(Protocol):
    """What the coordinator needs from a feature (see FEATURES)."""

    name: str  # e.g. "Subtitle sync", in logs and startup errors
    option: str  # the setting that turns the feature on
    failure_key: str  # the counter for an unexpected error in a folder
    summary_rows: Sequence[SummaryRow]  # its counters and summary labels

    def required_tools(self, options: dict[str, Any]) -> list[tuple[str, str]]:
        """(tool, note) for each external program it needs with these options."""
        ...

    def process(self, run: Run, folder: Folder) -> Folder:
        """Do the feature's work in one folder; return the folder as it is now."""
        ...

    def history_parts(self, counts: dict[str, int], dry: bool) -> list[str]:
        """Its part of the one-line run summary in run-history.log."""
        ...


# Every folder goes through these in order: renaming first, so the other
# features see the new names.
FEATURES: Sequence[Feature] = (Renaming(), ImageSubtitles(), SubtitleSync())


class Run:
    """One pass over every media path, handing each folder to the enabled features.

    Also what the features share during the pass: the options, the state
    (progress from earlier runs), the counters and the time limit.
    """

    def __init__(
        self,
        options: dict[str, Any],
        features: Sequence[Feature] = FEATURES,
        *,
        state_path: Path = STATE_FILE,
        history_file: Path = HISTORY_FILE,
    ) -> None:
        self.options = options
        self.features = features
        self.dry: bool = options["dry_run"]
        self.state_path = state_path
        self.history_file = history_file
        self.state = load_state(state_path)
        self.counts = dict.fromkeys(
            (row.key for feature in features for row in feature.summary_rows), 0
        )
        self.started = time.monotonic()
        minutes = options["max_runtime_minutes"]
        self.deadline = self.started + minutes * 60 if minutes else None
        self.stopped_early = False

    def execute(self) -> dict[str, int]:
        """Run every enabled feature over the library; returns the counters."""
        enabled = [f for f in self.features if self.options[f.option]]
        log.info(
            "Run started: %s%s",
            ", ".join(f.name.lower() for f in enabled) or "no features enabled",
            " (dry run: changes are only logged)" if self.dry else "",
        )
        with suppress(tools.Stopped):  # a tool was killed; its file is unchanged
            for root in self.options["media_paths"] if enabled else []:
                if self.out_of_time():
                    break
                self.scan_root(Path(root), enabled)

        elapsed = (time.monotonic() - self.started) / 60
        stopped = self.stopped_early or tools.STOP.is_set()
        rows = [row for feature in self.features for row in feature.summary_rows]
        for line in summary_lines(rows, self.counts, elapsed, self.dry, stopped):
            log.info(line)
        parts = [
            p for f in self.features for p in f.history_parts(self.counts, self.dry)
        ]
        if not self.dry:
            failed = sum(self.counts[f.failure_key] for f in self.features)
            parts.append(f"{failed} failed")
        write_history(parts, elapsed, self.dry, stopped, self.history_file)
        return self.counts

    def scan_root(self, root: Path, features: Sequence[Feature]) -> None:
        if not root.is_dir():
            log.warning(
                "Media path %s does not exist or is not a folder, skipping", root
            )
            return
        log.info("Scanning %s", root)
        for folder in walk(
            root,
            self.options["video_extensions"],
            self.options["subtitle_extensions"],
            self.options["fuzzy_matching"],
        ):
            for feature in features:
                if self.out_of_time():
                    return
                with self.guard(folder.path, folder.root, feature.failure_key):
                    folder = feature.process(self, folder)

    # ----------------------------------------------------------------- for features

    def out_of_time(self) -> bool:
        """True once a stop was requested or the maximum run time has passed."""
        if tools.STOP.is_set():
            return True
        if self.deadline is not None and time.monotonic() > self.deadline:
            if not self.stopped_early:
                log.info(
                    "Reached max runtime of %s min; the rest continues next run",
                    self.options["max_runtime_minutes"],
                )
                self.stopped_early = True
            return True
        return False

    def excluded(self, path: Path) -> bool:
        """True if the path matches one of the exclude patterns."""
        return any(fnmatch(str(path), p) for p in self.options["exclude"])

    @contextmanager
    def guard(self, path: Path, root: Path, count_key: str) -> Iterator[None]:
        """Log an unexpected error with one file or folder, count it, carry on."""
        try:
            yield
        except Exception:
            log.exception("Unexpected error with %s; skipping it", rel(path, root))
            self.counts[count_key] += 1


# --------------------------------------------------------------------------- app


def missing_tools(
    options: dict[str, Any], features: Sequence[Feature] = FEATURES
) -> list[str]:
    """One line per external tool an enabled feature needs but can't find."""
    return [
        f"{tool} not found; {feature.name}{f' ({note})' if note else ''} needs it"
        for feature in features
        if options[feature.option]
        for tool, note in feature.required_tools(options)
        if shutil.which(tool) is None
    ]


def run_safely(options: dict[str, Any]) -> None:
    """One run; an unexpected error ends that run, not the app."""
    try:
        Run(options).execute()
    except Exception:
        log.exception("Run failed; trying again at the next run time")


def next_run(now: datetime, times: list[str]) -> datetime:
    """The next daily run time after now (local time); times must not be empty."""
    candidates = []
    for t in times:
        hour, minute = map(int, t.split(":"))
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at <= now:
            at += timedelta(days=1)
        candidates.append(at)
    return min(candidates)


def sleep_until(when: datetime) -> bool:
    """Sleep until when (local time); False if a stop was requested meanwhile."""
    while not tools.STOP.is_set():
        remaining = (when - datetime.now()).total_seconds()
        if remaining <= 0:
            return True
        time.sleep(min(remaining, 1))
    return False


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    try:
        options = load_options()
    except (OSError, JSONDecodeError) as exc:
        log.error("Could not read options: %s", exc)
        return 1
    level = logging.getLevelNamesMapping().get(str(options["log_level"]).upper())
    logging.getLogger().setLevel(level or logging.INFO)
    signal.signal(signal.SIGTERM, tools.request_stop)
    signal.signal(signal.SIGINT, tools.request_stop)
    problems = missing_tools(options)
    if problems:
        log.error(
            "Bellyfin can't start:\n%s\nInstall what's missing, or turn off the "
            "features that need it in the app's settings.",
            "\n".join(f"  - {p}" for p in problems),
        )
        return 1
    times = options["schedule_times"]
    log.info(
        "Bellyfin %s started. Run times: %s (time zone %s)",
        VERSION,
        ", ".join(times) or "none",
        os.environ.get("TZ") or time.strftime("%Z"),
    )
    if options["run_on_start"]:
        run_safely(options)
    if not times:
        log.info(
            "No run times set, so Bellyfin stops here. "
            "Add times under Schedule to keep it running."
        )
        return 0
    while not tools.STOP.is_set():
        when = next_run(datetime.now(), times)
        log.info("Next run: %s", when.strftime("%a %d %b %H:%M"))
        if not sleep_until(when):
            break
        run_safely(options)
    log.info("Bellyfin stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
