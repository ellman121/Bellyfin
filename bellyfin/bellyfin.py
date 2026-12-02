#!/usr/bin/env python3
"""Bellyfin: keeps a Jellyfin media library tidy.

The app stays running and starts a run at the configured daily times (and once
on start, if enabled). Each run walks the media paths folder by folder and, for
every feature that's enabled:

1. tidies file names ("Title (Year).ext", matching subtitle and sidecar names),
2. removes image-based subtitle tracks from MKVs after saving them (strip.py),
3. aligns external subtitles to the audio with ffsubsync.

Progress is kept in a state file, so an interrupted run resumes where it stopped
and files that were already handled are skipped on later runs. One global
dry_run switch makes every feature only log what it would do.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass, field
from fnmatch import fnmatch
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional

import strip
from naming import (
    EPISODE_RE,
    clean_video_stem,
    subtitle_name,
    subtitle_tags,
    words,
)

OPTIONS_FILE = Path(os.environ.get("BELLYFIN_OPTIONS_FILE", "/data/options.json"))
STATE_FILE = Path(os.environ.get("BELLYFIN_STATE_FILE", "/data/state.json"))
FFSUBSYNC = os.environ.get("BELLYFIN_FFSUBSYNC", "ffsubsync")
# Mapped from the app's config folder, so it's reachable over Samba/SSH.
UNDO_FILE = Path(os.environ.get("BELLYFIN_UNDO_FILE", "/config/undo-renames.sh"))
HISTORY_FILE = Path(os.environ.get("BELLYFIN_HISTORY_FILE", "/config/run-history.log"))
HISTORY_MAX_LINES = 1000
VERSION = os.environ.get("BELLYFIN_VERSION", "dev")

STATE_VERSION = 1
BACKUP_SUFFIX = ".orig"
TMP_SUFFIX = ".bellyfin-tmp"
# A subtitle belongs to a video when its name starts with the video's name followed
# by one of these characters (or nothing), the same rule Jellyfin uses. That covers
# "Movie.en.srt", "Movie.de.forced.srt", "Movie[Eng][Subs].srt", "Movie - English.srt".
TAG_SEPARATORS = frozenset(".-_ [(")
# A framerate scale this close to 1.0 counts as "no framerate change".
FRAMERATE_EPSILON = 0.0005
# Like Jellyfin: a folder containing this file is skipped, with everything below it.
IGNORE_MARKER = ".ignore"
SKIP_DIRS = {
    "@eaDir",
    "#recycle",
    "lost+found",
    "$RECYCLE.BIN",
    "System Volume Information",
}

# Internal (flat) option names and their defaults. The settings page groups them
# into sections; OPTION_SECTIONS maps each one to its place there.
DEFAULTS: dict = {
    "schedule_times": ["03:30"],
    "run_on_start": True,
    "dry_run": True,
    "max_runtime_minutes": 0,
    "media_paths": ["/media"],
    "video_extensions": ["mkv", "mp4", "m4v", "avi", "mov", "webm"],
    "subtitle_extensions": ["srt"],
    "exclude": [],
    "fuzzy_matching": True,
    "untagged_language": "en",
    "rename_files": True,
    "sync_subtitles": True,
    "min_offset_seconds": 0.2,
    "max_offset_seconds": 60,
    "keep_backups": True,
    "retry_failed": False,
    "timeout_minutes": 30,
    "extra_args": "",
    "strip_image_subtitles": False,
    "image_subtitle_location": "archive",
    "log_level": "info",
}
OPTION_SECTIONS: dict[str, tuple[str, str]] = {
    "schedule_times": ("schedule", "times"),
    "run_on_start": ("schedule", "run_on_start"),
    "dry_run": ("schedule", "dry_run"),
    "max_runtime_minutes": ("schedule", "max_runtime_minutes"),
    "media_paths": ("library", "media_paths"),
    "video_extensions": ("library", "video_extensions"),
    "subtitle_extensions": ("library", "subtitle_extensions"),
    "exclude": ("library", "exclude"),
    "fuzzy_matching": ("library", "fuzzy_matching"),
    "untagged_language": ("library", "untagged_language"),
    "rename_files": ("file_renaming", "enabled"),
    "sync_subtitles": ("subtitle_sync", "enabled"),
    "min_offset_seconds": ("subtitle_sync", "min_offset_seconds"),
    "max_offset_seconds": ("subtitle_sync", "max_offset_seconds"),
    "keep_backups": ("subtitle_sync", "keep_backups"),
    "retry_failed": ("subtitle_sync", "retry_failed"),
    "timeout_minutes": ("subtitle_sync", "timeout_minutes"),
    "extra_args": ("subtitle_sync", "extra_args"),
    "strip_image_subtitles": ("image_subtitles", "enabled"),
    "image_subtitle_location": ("image_subtitles", "location"),
    "log_level": ("advanced", "log_level"),
}
TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
# Remuxing a large Blu-ray episode over USB on a Pi can take a while.
STRIP_TIMEOUT_SECONDS = 4 * 3600
# MKV results that aren't retried while the file is unchanged.
STRIP_DONE = {"clean", "stripped", "kept", "unreadable"}

OFFSET_RE = re.compile(r"offset seconds:\s*(-?\d+(?:\.\d+)?)")
FRAMERATE_RE = re.compile(r"framerate scale factor:\s*(\d+(?:\.\d+)?)")
LOW_QUALITY_RE = re.compile(r"low-quality alignment \(([^)]*)\)")

# Outcomes. DONE statuses are never retried while the file is unchanged.
SYNCED = "synced"  # subtitle rewritten with corrected timing
IN_SYNC = "in_sync"  # offset below threshold, file left untouched
LOW_QUALITY = "low_quality"  # alignment untrustworthy, file left untouched
FAILED = "failed"  # ffsubsync errored or timed out
DONE = {SYNCED, IN_SYNC}

log = logging.getLogger("bellyfin")
_stop_requested = False
_root: Optional[Path] = None  # media path being scanned, for shorter log lines


def rel(path: Path) -> str:
    """Path relative to the media path being scanned, for log lines."""
    if _root is not None:
        try:
            return str(path.relative_to(_root)) or "."
        except ValueError:
            pass
    return str(path)


@dataclass
class Job:
    subtitle: Path
    video: Path


@dataclass
class Outcome:
    status: str
    offset: Optional[float] = None
    framerate: Optional[float] = None
    detail: str = ""


# --------------------------------------------------------------------------- options/state


def load_options(path: Path = OPTIONS_FILE) -> dict:
    """Read the settings (grouped in sections) into the flat internal names.

    Older flat settings files (before the sections existed) are still read.
    """
    raw: dict = {}
    if path.is_file():
        raw = json.loads(path.read_text())
    else:
        log.warning("No options file at %s, using defaults", path)
    options = dict(DEFAULTS)
    for key, (section, field_name) in OPTION_SECTIONS.items():
        if isinstance(raw.get(section), dict) and field_name in raw[section]:
            options[key] = raw[section][field_name]
        elif key in raw:
            options[key] = raw[key]
    options["video_extensions"] = [
        e.lower().lstrip(".") for e in options["video_extensions"]
    ]
    options["subtitle_extensions"] = [
        e.lower().lstrip(".") for e in options["subtitle_extensions"]
    ]
    times = []
    for t in options["schedule_times"] or []:
        m = TIME_RE.match(str(t).strip())
        if m:
            times.append(f"{int(m.group(1)):02d}:{m.group(2)}")
        else:
            log.error("Ignoring run time %r: use HH:MM, e.g. 03:30", t)
    options["schedule_times"] = sorted(set(times))
    return options


def load_state(path: Path = STATE_FILE) -> dict:
    if not path.is_file():
        return {"version": STATE_VERSION, "files": {}}
    try:
        state = json.loads(path.read_text())
    except json.JSONDecodeError:
        broken = path.with_suffix(".broken.json")
        path.replace(broken)
        log.error(
            "State file was unreadable; moved it to %s and starting fresh", broken
        )
        return {"version": STATE_VERSION, "files": {}}
    state.setdefault("files", {})
    return state


def save_state(state: dict, path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True))
    os.replace(tmp, path)


# --------------------------------------------------------------------------- discovery


@dataclass
class Folder:
    path: Path
    entries: list[str]  # file and folder names, sorted
    videos: dict[str, str]  # lowercased stem -> video file name
    jobs: list[Job] = field(default_factory=list)


def walk(
    root: Path, video_exts: list[str], sub_exts: list[str], fuzzy: bool = True
) -> Iterator[Folder]:
    """Yield every folder under root that contains at least one video."""
    for dirpath, dirnames, filenames in os.walk(root):
        if IGNORE_MARKER in filenames:
            log.info("Ignored (has %s): %s", IGNORE_MARKER, rel(Path(dirpath)))
            dirnames[:] = []
            continue
        dirnames[:] = sorted(
            d for d in dirnames if not d.startswith(".") and d not in SKIP_DIRS
        )
        folder = scan_folder(
            Path(dirpath), filenames, dirnames, video_exts, sub_exts, fuzzy
        )
        if folder is not None:
            yield folder


def rescan(
    folder: Folder, video_exts: list[str], sub_exts: list[str], fuzzy: bool
) -> Folder:
    names = os.listdir(folder.path)
    dirnames = [n for n in names if (folder.path / n).is_dir()]
    filenames = [n for n in names if n not in dirnames]
    return (
        scan_folder(folder.path, filenames, dirnames, video_exts, sub_exts, fuzzy)
        or folder
    )


def scan_folder(
    path: Path,
    filenames: list[str],
    dirnames: list[str],
    video_exts: list[str],
    sub_exts: list[str],
    fuzzy: bool,
) -> Optional[Folder]:
    videos: dict[str, str] = {}
    # Earlier extensions in the option list win when several videos share a name.
    for ext in reversed(video_exts):
        for name in filenames:
            if name.lower().endswith("." + ext) and not name.startswith("."):
                videos[name[: -len(ext) - 1].lower()] = name
    if not videos:
        return None
    folder = Folder(path, sorted(filenames + list(dirnames)), videos)
    for name in sorted(filenames):
        if name.startswith("."):
            continue
        ext = next((e for e in sub_exts if name.lower().endswith("." + e)), None)
        if ext is None:
            continue
        stem = name[: -len(ext) - 1]
        video = match_video(stem, videos)
        if video is None and fuzzy:
            video = fuzzy_match_video(stem, videos)
            if video is not None:
                log.debug("Paired by name similarity: %s -> %s", name, video)
        if video is None:
            level = logging.INFO if fuzzy else logging.DEBUG
            log.log(level, "No unambiguous video for %s, skipping", path / name)
            continue
        folder.jobs.append(Job(path / name, path / video))
    return folder


def find_jobs(
    root: Path, video_exts: list[str], sub_exts: list[str], fuzzy: bool = True
) -> Iterator[Job]:
    """Yield (subtitle, video) pairs under root, matched by file name."""
    for folder in walk(root, video_exts, sub_exts, fuzzy):
        yield from folder.jobs


def match_video(sub_stem: str, videos: dict[str, str]) -> Optional[str]:
    """Return the video whose name prefixes the subtitle's name, longest match first.

    Longest-first keeps "Movie 2.en.srt" on "Movie 2.mkv" rather than "Movie.mkv".
    The separator check keeps "Show S01E10.srt" off "Show S01E1.mkv".
    """
    stem = sub_stem.lower()
    best: Optional[str] = None
    for video_stem in videos:
        if not stem.startswith(video_stem):
            continue
        if len(stem) > len(video_stem) and stem[len(video_stem)] not in TAG_SEPARATORS:
            continue
        if best is None or len(video_stem) > len(best):
            best = video_stem
    return videos[best] if best is not None else None


def fuzzy_match_video(sub_stem: str, videos: dict[str, str]) -> Optional[str]:
    """Fallback for subtitles whose name doesn't start with the video's name.

    - A subtitle naming an episode (S01E10) only considers videos naming it too.
    - One video in the folder: that's the one.
    - Several: count the subtitle's words that appear in only one video's name
      (e.g. "two", "towers", "2002" among the Lord of the Rings films). The video
      with the most such words wins, but only if it beats every other video.
    """
    sub_words = words(sub_stem)
    episodes = {w for w in sub_words if EPISODE_RE.match(w)}
    # A subtitle naming an episode (S01E10) may only pair with a video naming it too.
    candidates = {
        stem: name
        for stem, name in videos.items()
        if not episodes or episodes & words(stem)
    }
    if not candidates:
        return None
    videos = candidates
    if len(videos) == 1:
        return next(iter(videos.values()))
    video_words = {stem: words(stem) for stem in videos}
    scores = []
    for stem, ws in video_words.items():
        others = set().union(*(w for s, w in video_words.items() if s != stem))
        scores.append((len(sub_words & (ws - others)), stem))
    scores.sort(reverse=True)
    best, runner_up = scores[0][0], scores[1][0]
    if best == 0 or best == runner_up:
        return None
    return videos[scores[0][1]]


# --------------------------------------------------------------------------- renaming


def plan_renames(folder: Folder, untagged_language: str) -> list[list[tuple[str, str]]]:
    """Per video, the (old, new) names that tidy it, its sidecars and its subtitles.

    A video's group is all-or-nothing: if any target name is taken, nothing in
    that group is renamed, so subtitles never end up detached from their video.
    """
    existing = set(folder.entries)
    video_names = set(folder.videos.values())
    subs_by_video: dict[str, list[str]] = defaultdict(list)
    for job in folder.jobs:
        subs_by_video[job.video.name].append(job.subtitle.name)
    paired_subs = {name for subs in subs_by_video.values() for name in subs}
    claimed: set[str] = set()
    groups = []

    for video in sorted(video_names):
        old_stem, ext = os.path.splitext(video)
        new_stem = clean_video_stem(old_stem)
        group: list[tuple[str, str]] = []
        if new_stem != old_stem:
            group.append((video, new_stem + ext))
            for entry in folder.entries:
                if (
                    entry in video_names
                    or entry in paired_subs
                    or entry.startswith(".")
                ):
                    continue
                if (
                    entry.endswith(BACKUP_SUFFIX)
                    and entry[: -len(BACKUP_SUFFIX)] in paired_subs
                ):
                    continue  # moved together with its subtitle below
                if (
                    match_video(entry, folder.videos) == video
                ):  # poster, .nfo, trickplay, …
                    group.append((entry, new_stem + entry[len(old_stem) :]))
        for sub in sorted(subs_by_video.get(video, [])):
            sub_stem, sub_ext = sub.rsplit(".", 1)
            language, flags = subtitle_tags(sub_stem, old_stem)
            target = subtitle_name(
                new_stem, language, flags, sub_ext, untagged_language
            )
            if target != sub:
                group.append((sub, target))
                if sub + BACKUP_SUFFIX in existing:
                    group.append((sub + BACKUP_SUFFIX, target + BACKUP_SUFFIX))
        if not group:
            continue

        sources = {old for old, _ in group}
        targets = [new for _, new in group]
        conflicts = sorted(
            {t for t in targets if targets.count(t) > 1}
            | {t for t in targets if t in claimed}
            | {
                t
                for t in targets
                if t in existing
                and t not in sources
                and not _same_name_ignoring_case(t, sources)
            }
        )
        if conflicts:
            log.warning(
                "Not renaming %s: name(s) already taken: %s",
                rel(folder.path / video),
                ", ".join(conflicts),
            )
            continue
        claimed.update(targets)
        groups.append(group)
    return groups


def _same_name_ignoring_case(target: str, sources: set[str]) -> bool:
    return any(target.lower() == s.lower() for s in sources)


def apply_renames(
    folder: Folder,
    groups: list[list[tuple[str, str]]],
    state_files: dict,
    undo_file: Optional[Path] = None,
    *other_state: dict,
) -> int:
    """Rename on disk, carry state records along, and log an undo script."""
    undo: list[str] = []
    done = 0
    try:
        for group in groups:
            for old, new in group:
                src, dst = folder.path / old, folder.path / new
                if dst.exists() and not (src.exists() and os.path.samefile(src, dst)):
                    log.warning(
                        "Not renaming %s: %s appeared in the meantime", rel(src), new
                    )
                    continue
                os.rename(src, dst)
                undo.append(f"mv -n -- {shlex.quote(str(dst))} {shlex.quote(str(src))}")
                for records in (state_files, *other_state):
                    if str(src) in records:
                        records[str(dst)] = records.pop(str(src))
                log.info("  %s → %s", old, new)
                done += 1
    finally:
        if undo:
            write_undo(undo, undo_file or UNDO_FILE)
    return done


def write_undo(lines: list[str], undo_file: Path) -> None:
    try:
        undo_file.parent.mkdir(parents=True, exist_ok=True)
        new = not undo_file.exists()
        with undo_file.open("a") as f:
            if new:
                f.write(
                    "#!/bin/sh\n# Undo renames made by Bellyfin. Newest blocks are at the end;\n"
                    "# run blocks in reverse order to undo several runs.\n"
                )
            f.write(f"\n# {datetime.now().isoformat(timespec='seconds')}\n")
            f.write("\n".join(reversed(lines)) + "\n")
        if new:
            undo_file.chmod(0o755)
    except OSError as exc:
        log.error(
            "Could not write undo file %s: %s. Renames were:\n%s",
            undo_file,
            exc,
            "\n".join(lines),
        )


# --------------------------------------------------------------------------- decisions


def fingerprint(path: Path) -> dict:
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def should_process(
    record: Optional[dict], sub_fp: dict, video_fp: dict, retry_failed: bool
) -> bool:
    if record is None or record.get("subtitle") != sub_fp:
        return True  # new, or the subtitle changed since we last saw it
    if record.get("status") in DONE:
        return False
    # Failed or low quality before: try again only if asked to, or the video changed.
    return retry_failed or record.get("video") != video_fp


# --------------------------------------------------------------------------- ffsubsync


def run_ffsubsync(job: Job, out: Path, options: dict) -> tuple[int, str]:
    cmd = [
        FFSUBSYNC,
        str(job.video),
        "-i",
        str(job.subtitle),
        "-o",
        str(out),
        "--max-offset-seconds",
        str(options["max_offset_seconds"]),
        "--skip-sync-on-low-quality",
        "--quality-max-offset-seconds",
        str(options["max_offset_seconds"]),
    ]
    cmd += shlex.split(options.get("extra_args") or "")
    # Lowest CPU and IO priority so playback on the same box keeps priority.
    prefix = ["nice", "-n", "19"] if shutil.which("nice") else []
    if shutil.which("ionice"):
        prefix += ["ionice", "-c", "3"]
    env = dict(os.environ, TQDM_DISABLE="1")
    log.debug("Running: %s", shlex.join(prefix + cmd))
    # cwd matters: ffsubsync writes a temporary ffsubsync.log into the working directory.
    proc = subprocess.run(
        prefix + cmd,
        cwd=out.parent,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
        timeout=options["timeout_minutes"] * 60,
    )
    return proc.returncode, proc.stdout


def interpret(returncode: int, output: str, out: Path, min_offset: float) -> Outcome:
    """Turn ffsubsync's exit code and log into an Outcome.

    ffsubsync exits 0 even when syncing fails, so the log is the source of truth.
    """
    offset_m = OFFSET_RE.search(output)
    rate_m = FRAMERATE_RE.search(output)
    offset = float(offset_m.group(1)) if offset_m else None
    rate = float(rate_m.group(1)) if rate_m else None

    if returncode != 0 or "failed to sync" in output or offset is None:
        return Outcome(FAILED, offset, rate, tail(output))
    low_q = LOW_QUALITY_RE.search(output)
    if low_q:
        return Outcome(LOW_QUALITY, offset, rate, low_q.group(1))
    if not out.is_file() or out.stat().st_size == 0:
        return Outcome(FAILED, offset, rate, "ffsubsync produced no output")
    # Compare the magnitude ourselves: ffsubsync's --suppress-output-if-offset-less-than
    # compares the signed offset, which would also suppress large negative offsets.
    rate_changed = rate is not None and abs(rate - 1.0) > FRAMERATE_EPSILON
    if abs(offset) < min_offset and not rate_changed:
        return Outcome(IN_SYNC, offset, rate)
    return Outcome(SYNCED, offset, rate)


def tail(text: str, lines: int = 15) -> str:
    return "\n".join(text.strip().splitlines()[-lines:])


def replace_atomically(src: Path, dest: Path) -> None:
    """Copy src over dest without a moment where dest is half-written."""
    tmp = dest.with_name("." + dest.name + TMP_SUFFIX)
    shutil.copyfile(src, tmp)
    try:
        shutil.copymode(dest, tmp)
    except OSError:
        pass
    os.replace(tmp, dest)


def process(job: Job, record: Optional[dict], options: dict) -> Outcome:
    with tempfile.TemporaryDirectory(prefix="bellyfin-") as tmpdir:
        out = Path(tmpdir) / ("synced" + job.subtitle.suffix)
        try:
            code, output = run_ffsubsync(job, out, options)
        except subprocess.TimeoutExpired:
            return Outcome(
                FAILED, detail=f"timed out after {options['timeout_minutes']} min"
            )
        log.debug("ffsubsync output:\n%s", output)
        outcome = interpret(code, output, out, options["min_offset_seconds"])
        if outcome.status != SYNCED or options["dry_run"]:
            return outcome

        if options["keep_backups"]:
            backup = job.subtitle.with_name(job.subtitle.name + BACKUP_SUFFIX)
            # Keep an existing backup unless we know the subtitle was replaced since
            # (then the current file is the new original). With no record we can't
            # tell, so the older backup wins.
            if not backup.exists() or record is not None:
                shutil.copy2(job.subtitle, backup)
        replace_atomically(out, job.subtitle)
        return outcome


# --------------------------------------------------------------------------- main loop


def _request_stop(signum, _frame) -> None:
    global _stop_requested
    _stop_requested = True
    log.warning(
        "Received signal %s; stopping (a running file is finished or rolled back first)",
        signum,
    )


COUNT_KEYS = (
    SYNCED,
    IN_SYNC,
    LOW_QUALITY,
    FAILED,
    "skipped",
    "sync_planned",
    "renamed",
    "rename_planned",
    "stripped",
    "strip_planned",
    "tracks_saved",
    "tracks_planned",
    "tracks_kept",
    "strip_skipped",
    "strip_failed",
)


def run(options: dict, state_path: Path = STATE_FILE) -> dict:
    """One pass over every media path, running each enabled feature per folder."""
    state = load_state(state_path)
    files: dict = state["files"]
    state.setdefault("mkv", {})
    counts = dict.fromkeys(COUNT_KEYS, 0)
    started = time.monotonic()
    deadline = (
        started + options["max_runtime_minutes"] * 60
        if options["max_runtime_minutes"]
        else None
    )
    dry = options["dry_run"]

    features = [
        name
        for key, name in (
            ("rename_files", "file renaming"),
            ("strip_image_subtitles", "image subtitle removal"),
            ("sync_subtitles", "subtitle sync"),
        )
        if options[key]
    ]
    log.info(
        "Run started: %s%s",
        ", ".join(features) or "no features enabled",
        " (dry run: changes are only logged)" if dry else "",
    )
    stopped_early = False
    global _root

    def out_of_time() -> bool:
        nonlocal stopped_early
        if _stop_requested:
            return True
        if deadline and time.monotonic() > deadline:
            if not stopped_early:
                log.info(
                    "Reached max runtime of %s min; the rest continues next run",
                    options["max_runtime_minutes"],
                )
            stopped_early = True
            return True
        return False

    for root_str in options["media_paths"] if features else []:
        root = Path(root_str)
        if not root.is_dir():
            log.warning(
                "Media path %s does not exist or is not a folder, skipping", root
            )
            continue
        _root = root
        log.info("Scanning %s", root)
        for folder in walk(
            root,
            options["video_extensions"],
            options["subtitle_extensions"],
            options["fuzzy_matching"],
        ):
            if out_of_time():
                break
            patterns = options["exclude"]
            # A folder with any excluded entry is never renamed; excluded files aren't touched.
            touched = any(
                fnmatch(str(folder.path / e), p)
                for e in folder.entries
                for p in patterns
            )
            if options["rename_files"] and not touched:
                folder = tidy_names(folder, options, files, counts, state_path, state)
            if options["strip_image_subtitles"]:
                strip_folder(
                    folder, root, options, counts, state, state_path, out_of_time
                )
            if options["sync_subtitles"]:
                for job in folder.jobs:
                    if any(fnmatch(str(job.subtitle), p) for p in patterns):
                        continue
                    if out_of_time():
                        break
                    sync_one(job, files, options, counts, state, state_path)
            if out_of_time():
                break
        if out_of_time():
            break

    elapsed = (time.monotonic() - started) / 60
    stopped_early = stopped_early or _stop_requested
    for line in summary_lines(counts, elapsed, dry, stopped_early):
        log.info(line)
    write_history(counts, elapsed, dry, stopped_early)
    return counts


# (count key, label, label in a dry run); rows with a zero count are left out
SUMMARY_ROWS = [
    ("renamed", "files renamed", "files renamed"),
    ("rename_planned", "files would be renamed", "files would be renamed"),
    (
        "stripped",
        "MKV files stripped of image subtitles",
        "MKV files stripped of image subtitles",
    ),
    (
        "strip_planned",
        "MKV files would be stripped of image subtitles",
        "MKV files would be stripped of image subtitles",
    ),
    (
        "tracks_saved",
        "image subtitle tracks saved and removed",
        "image subtitle tracks saved and removed",
    ),
    (
        "tracks_planned",
        "image subtitle tracks would be saved and removed",
        "image subtitle tracks would be saved and removed",
    ),
    (
        "tracks_kept",
        "image subtitle tracks kept (can't be saved, see warnings)",
        "image subtitle tracks would be kept (can't be saved)",
    ),
    (
        "strip_skipped",
        "MKV files skipped (see warnings)",
        "MKV files skipped (see warnings)",
    ),
    (
        "strip_failed",
        "MKV files left unchanged after an error",
        "MKV files left unchanged after an error",
    ),
    (SYNCED, "subtitles shifted", "subtitles shifted"),
    ("sync_planned", "subtitles would be checked", "subtitles would be checked"),
    (IN_SYNC, "subtitles in sync, unchanged", "subtitles in sync, unchanged"),
    (
        LOW_QUALITY,
        "subtitles with unreliable alignment, unchanged",
        "subtitles with unreliable alignment, unchanged",
    ),
    (
        FAILED,
        "subtitles failed (see errors above)",
        "subtitles failed (see errors above)",
    ),
    (
        "skipped",
        "subtitles already handled in earlier runs",
        "subtitles already handled in earlier runs",
    ),
]


def summary_lines(
    counts: dict, elapsed_min: float, dry: bool, stopped_early: bool
) -> list[str]:
    head = "Finished" if not stopped_early else "Stopped early (continues next run)"
    lines = [f"{head} in {elapsed_min:.1f} min{' (dry run)' if dry else ''}"]
    rows = [
        (counts[key], dry_label if dry else label)
        for key, label, dry_label in SUMMARY_ROWS
        if counts.get(key)
    ]
    if not rows:
        lines.append("  nothing to do")
    width = max((len(str(n)) for n, _ in rows), default=1)
    lines += [f"  {n:>{width}} {label}" for n, label in rows]
    if dry:
        lines.append(
            "Nothing was changed. Turn off dry run to apply the changes above."
        )
    return lines


def write_history(
    counts: dict,
    elapsed_min: float,
    dry: bool,
    stopped_early: bool,
    history_file: Optional[Path] = None,
) -> None:
    """Append a one-line run summary that survives app restarts (newest last)."""
    path = history_file or HISTORY_FILE
    if dry:
        parts = [
            f"{counts['rename_planned']} would be renamed",
            f"{counts['strip_planned']} MKVs would be stripped",
            f"{counts['sync_planned']} subtitles would be checked",
        ]
    else:
        parts = [
            f"{counts['renamed']} renamed",
            f"{counts['stripped']} MKVs stripped",
            f"{counts[SYNCED]} shifted",
            f"{counts[IN_SYNC]} in sync",
            f"{counts[LOW_QUALITY]} unreliable",
            f"{counts[FAILED] + counts['strip_failed']} failed",
            f"{counts['skipped']} already handled",
        ]
    flags = (" [dry run]" if dry else "") + (
        " [stopped early]" if stopped_early else ""
    )
    line = (
        f"{datetime.now().strftime('%Y-%m-%d %H:%M')}  {elapsed_min:6.1f} min  "
        + " · ".join(parts)
        + flags
    )
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        old = path.read_text().splitlines() if path.exists() else []
        path.write_text("\n".join((old + [line])[-HISTORY_MAX_LINES:]) + "\n")
    except OSError as exc:
        log.warning("Could not write run history to %s: %s", path, exc)


def tidy_names(
    folder: Folder,
    options: dict,
    files: dict,
    counts: dict,
    state_path: Path,
    state: dict,
) -> Folder:
    groups = plan_renames(folder, options["untagged_language"])
    if not groups:
        return folder
    if options["dry_run"]:
        log.info("Would rename in %s:", rel(folder.path))
        for group in groups:
            for old, new in group:
                log.info("  %s → %s", old, new)
                counts["rename_planned"] += 1
        return folder
    log.info("Renamed in %s:", rel(folder.path))
    counts["renamed"] += apply_renames(folder, groups, files, None, state["mkv"])
    save_state(state, state_path)
    return rescan(
        folder,
        options["video_extensions"],
        options["subtitle_extensions"],
        options["fuzzy_matching"],
    )


def sync_one(
    job: Job, files: dict, options: dict, counts: dict, state: dict, state_path: Path
) -> None:
    key = str(job.subtitle)
    record = files.get(key)
    sub_fp, video_fp = fingerprint(job.subtitle), fingerprint(job.video)
    if not should_process(record, sub_fp, video_fp, options["retry_failed"]):
        counts["skipped"] += 1
        return
    if options["dry_run"]:
        # Fast dry run: list what would be checked instead of running ffsubsync.
        reason = (
            "new"
            if record is None
            else (
                "changed since last check"
                if record.get("subtitle") != sub_fp
                else "retry"
            )
        )
        log.info("Would check %s (%s)", rel(job.subtitle), reason)
        counts["sync_planned"] += 1
        return
    log.info("Checking %s", rel(job.subtitle))
    t0 = time.monotonic()
    outcome = process(job, record, options)
    counts[outcome.status] += 1
    report(job, outcome, time.monotonic() - t0, options["dry_run"])
    if options["dry_run"]:
        return
    files[key] = {
        "status": outcome.status,
        "offset": outcome.offset,
        "framerate": outcome.framerate,
        "detail": outcome.detail[:500],
        "subtitle": fingerprint(job.subtitle),  # after any rewrite
        "video": video_fp,
        "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }
    save_state(state, state_path)


def strip_folder(
    folder: Folder,
    root: Path,
    options: dict,
    counts: dict,
    state: dict,
    state_path: Path,
    out_of_time,
) -> None:
    """Remove image subtitle tracks from the MKVs in one folder."""
    records: dict = state["mkv"]
    dry = options["dry_run"]
    location = options["image_subtitle_location"]
    for entry in folder.entries:  # leftovers from a run that was killed mid-remux
        if entry.startswith(".") and entry.endswith(strip.TMP_MKV_SUFFIX) and not dry:
            log.info("Removing leftover temp file %s", rel(folder.path / entry))
            try:
                (folder.path / entry).unlink()
            except OSError as exc:
                log.warning("  could not remove it: %s", exc)
    for video in sorted(folder.videos.values()):
        if not video.lower().endswith(".mkv"):
            continue
        mkv = folder.path / video
        if any(fnmatch(str(mkv), p) for p in options["exclude"]) or out_of_time():
            continue
        fp = fingerprint(mkv)
        record = records.get(str(mkv))
        if (
            record
            and record.get("fingerprint") == fp
            and record.get("status") in STRIP_DONE
        ):
            continue

        def remember(status: str, **extra) -> None:
            if dry:
                return
            records[str(mkv)] = {
                "status": status,
                "fingerprint": fingerprint(mkv),
                **extra,
                "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            save_state(state, state_path)

        try:
            plan = strip.inspect(mkv, root, location, options["untagged_language"])
        except (strip.StripError, subprocess.TimeoutExpired) as exc:
            log.error("Could not inspect %s: %s", rel(mkv), exc)
            counts["strip_failed"] += 1
            continue
        if plan is None:
            remember("clean")
            continue

        if dry:
            log.info("Would remove image subtitles from %s:", rel(mkv))
            for track in plan.tracks:
                if track.id in plan.candidates:
                    log.info(
                        "  %s → %s",
                        track.describe(),
                        strip.shown(plan.preview(track.id)),
                    )
                    counts["tracks_planned"] += 1
                else:
                    log.info("  %s: would be kept (can't be saved)", track.describe())
                    counts["tracks_kept"] += 1
            if plan.candidates:
                counts["strip_planned"] += 1
            continue

        if not plan.candidates:
            for track in plan.unextractable:
                log.warning(
                    "Keeping %s in %s: mkvextract can't save this format",
                    track.describe(),
                    rel(mkv),
                )
            counts["tracks_kept"] += len(plan.tracks)
            remember("kept", kept=len(plan.tracks))
            continue
        if mkv.stat().st_nlink > 1:
            log.warning(
                "Skipping %s: it is hard-linked; replacing it would break the link "
                "and use the space twice",
                rel(mkv),
            )
            counts["strip_skipped"] += 1
            continue
        enough, detail = strip.free_space_ok(mkv)
        if not enough:
            log.warning("Skipping %s: not enough free space (%s)", rel(mkv), detail)
            counts["strip_skipped"] += 1
            continue

        log.info("Removing image subtitles from %s", rel(mkv))
        if location == "archive":
            strip.ensure_archive_marker(root)
        t0 = time.monotonic()
        try:
            result = strip.strip(
                plan, STRIP_TIMEOUT_SECONDS, before_swap=lambda: not _stop_requested
            )
        except subprocess.TimeoutExpired:
            log.error(
                "  left unchanged: timed out after %d min", STRIP_TIMEOUT_SECONDS // 60
            )
            counts["strip_failed"] += 1
            continue
        except (strip.StripError, OSError) as exc:
            log.error("  left unchanged: %s", exc)
            counts["strip_failed"] += 1
            continue
        if result.status == "skipped":
            log.warning("  left unchanged: %s", result.detail)
            counts["strip_skipped"] += 1
            remember("unreadable", detail=result.detail)
        elif result.status == "kept":
            counts["tracks_kept"] += result.kept
            remember("kept", kept=result.kept)
        else:
            log.info(
                "  done: %d track(s) removed%s (took %.0f s)",
                result.saved,
                f", {result.kept} kept" if result.kept else "",
                time.monotonic() - t0,
            )
            counts["stripped"] += 1
            counts["tracks_saved"] += result.saved
            counts["tracks_kept"] += result.kept
            remember(
                "stripped" if not result.kept else "kept",
                saved=result.saved,
                kept=result.kept,
            )


def report(job: Job, o: Outcome, took: float, dry: bool) -> None:
    offset = f"{o.offset:+.2f} s" if o.offset is not None else "n/a"
    rate = (
        f", framerate ×{o.framerate:.3f}"
        if o.framerate and abs(o.framerate - 1) > FRAMERATE_EPSILON
        else ""
    )
    took_s = f"{took:.0f} s"
    if o.status == SYNCED:
        log.info(
            "  %s by %s%s (took %s)",
            "would shift" if dry else "shifted",
            offset,
            rate,
            took_s,
        )
    elif o.status == IN_SYNC:
        log.info("  in sync, unchanged (off by %s, took %s)", offset, took_s)
    elif o.status == LOW_QUALITY:
        log.warning("  unreliable alignment, unchanged: %s", o.detail)
    else:
        log.error("  failed: %s", o.detail or "unknown error")


def next_run(now: datetime, times: list[str]) -> datetime:
    """The next daily run time after now (local time)."""
    candidates = []
    for t in times:
        hour, minute = map(int, t.split(":"))
        at = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at <= now:
            at += timedelta(days=1)
        candidates.append(at)
    return min(candidates)


def sleep_until(when: datetime) -> bool:
    """Sleep until when; False if a stop was requested meanwhile."""
    while not _stop_requested:
        remaining = (when - datetime.now()).total_seconds()
        if remaining <= 0:
            return True
        time.sleep(min(remaining, 5))
    return False


def main() -> int:
    try:
        options = load_options()
    except (OSError, json.JSONDecodeError) as exc:
        logging.basicConfig(level=logging.INFO)
        log.error("Could not read options: %s", exc)
        return 1
    logging.basicConfig(
        level=getattr(logging, str(options["log_level"]).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    missing = [
        tool
        for tool, needed in (
            (FFSUBSYNC, options["sync_subtitles"]),
            (strip.MKVMERGE, options["strip_image_subtitles"]),
            (strip.MKVEXTRACT, options["strip_image_subtitles"]),
            (strip.FFPROBE, options["strip_image_subtitles"]),
        )
        if needed and shutil.which(tool) is None and not Path(tool).is_file()
    ]
    if missing:
        log.error("Required tool(s) not found: %s", ", ".join(missing))
        return 1
    times = options["schedule_times"]
    log.info(
        "Bellyfin %s started. Run times: %s (time zone %s)",
        VERSION,
        ", ".join(times) or "none",
        os.environ.get("TZ") or time.strftime("%Z"),
    )
    if options["run_on_start"]:
        run(options)
    if not times:
        log.info(
            "No run times set, so Bellyfin stops here. Add times under Schedule to keep it running."
        )
        return 0
    while not _stop_requested:
        when = next_run(datetime.now(), times)
        log.info("Next run: %s", when.strftime("%a %d %b %H:%M"))
        if not sleep_until(when):
            break
        run(options)
    log.info("Bellyfin stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
