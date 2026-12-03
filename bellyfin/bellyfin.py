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

import sys

# Checked before the other imports, some of which need newer Python features.
# (ruff assumes 3.12 already; this is for running the app on an older Python.)
if sys.version_info < (3, 12):  # noqa: UP036
    sys.exit(
        "Bellyfin can't start: it needs Python 3.12 or newer, "
        f"but this is Python {sys.version.split()[0]}."
    )

import json
import logging
import os
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

import strip
import tools
from naming import (
    EPISODE_RE,
    LANGUAGE_ALIASES,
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
SKIP_DIRS = frozenset(
    {
        "@eaDir",
        "#recycle",
        "lost+found",
        "$RECYCLE.BIN",
        "System Volume Information",
    }
)

# Internal (flat) option names and their defaults. The settings page groups them
# into sections; OPTION_SECTIONS maps each one to its place there.
DEFAULTS: dict[str, Any] = {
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
LANGUAGE_CODE_RE = re.compile(r"^[a-z]{2}$")
# Remuxing a large Blu-ray episode over USB on a Pi can take a while.
STRIP_TIMEOUT_SECONDS = 4 * 3600
# MKV results that aren't retried while the file is unchanged.
STRIP_DONE = frozenset({"clean", "stripped", "kept", "unreadable"})

OFFSET_RE = re.compile(r"offset seconds:\s*(-?\d+(?:\.\d+)?)")
FRAMERATE_RE = re.compile(r"framerate scale factor:\s*(\d+(?:\.\d+)?)")
LOW_QUALITY_RE = re.compile(r"low-quality alignment \(([^)]*)\)")

# Outcomes. DONE statuses are never retried while the file is unchanged.
SYNCED = "synced"  # subtitle rewritten with corrected timing
IN_SYNC = "in_sync"  # offset below threshold, file left untouched
LOW_QUALITY = "low_quality"  # alignment untrustworthy, file left untouched
FAILED = "failed"  # ffsubsync errored or timed out
DONE = frozenset({SYNCED, IN_SYNC})

log = logging.getLogger("bellyfin")


def rel(path: Path, root: Path | None) -> str:
    """path relative to root (the media path being scanned), for log lines."""
    if root is not None and path.is_relative_to(root):
        return str(path.relative_to(root)) or "."
    return str(path)


@dataclass
class Job:
    subtitle: Path
    video: Path


@dataclass
class Outcome:
    status: str
    offset: float | None = None
    framerate: float | None = None
    detail: str = ""


# --------------------------------------------------------------------------- options/state


def load_options(path: Path = OPTIONS_FILE) -> dict[str, Any]:
    """Read the settings (grouped in sections) into the flat internal names.

    Older flat settings files (before the sections existed) are still read.
    """
    raw: dict[str, Any] = {}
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
    options["untagged_language"] = language_option(options["untagged_language"])
    return options


def language_option(value: object) -> str:
    """The ISO 639-1 code for the untagged language setting ("eng" becomes "en")."""
    text = str(value).strip().lower()
    if text in LANGUAGE_ALIASES:
        return LANGUAGE_ALIASES[text]
    if LANGUAGE_CODE_RE.match(text):
        return text  # a code without known spellings, e.g. "cs"
    log.error(
        "Untagged language %r is not an ISO 639-1 code like en or ja; using en", value
    )
    return "en"


def load_state(path: Path = STATE_FILE) -> dict[str, Any]:
    """Progress from earlier runs: subtitles under "files", MKVs under "mkv"."""
    state = _read_state(path) if path.is_file() else {}
    version = state.setdefault("version", STATE_VERSION)
    if isinstance(version, int) and version > STATE_VERSION:
        log.warning("State file %s is from a newer Bellyfin; reading it anyway", path)
    state.setdefault("files", {})
    state.setdefault("mkv", {})
    return state


def _read_state(path: Path) -> dict[str, Any]:
    try:
        state = json.loads(path.read_text())
    except json.JSONDecodeError:
        state = None
    if isinstance(state, dict):
        return state
    broken = path.with_suffix(".broken.json")
    path.replace(broken)
    log.error("State file was unreadable; moved it to %s and starting fresh", broken)
    return {}


def save_state(state: dict[str, Any], path: Path = STATE_FILE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(state, separators=(",", ":")))
    os.replace(tmp, path)


# --------------------------------------------------------------------------- discovery


@dataclass
class Folder:
    root: Path  # the media path it was found under, for log lines
    path: Path
    entries: list[str]  # file and folder names, sorted
    videos: dict[str, str]  # lowercased stem -> video file name
    jobs: list[Job] = field(default_factory=list)


def walk(
    root: Path, video_exts: list[str], sub_exts: list[str], fuzzy: bool = True
) -> Iterator[Folder]:
    """Yield every folder under root that contains at least one video."""
    for dirpath, dirnames, filenames in os.walk(root):
        path = Path(dirpath)
        if IGNORE_MARKER in filenames:
            log.info("Ignored (has %s): %s", IGNORE_MARKER, rel(path, root))
            dirnames.clear()
            continue
        dirnames[:] = visible_dirs(dirnames)
        folder = scan_folder(
            root,
            path,
            filenames,
            dirnames,
            video_exts=video_exts,
            sub_exts=sub_exts,
            fuzzy=fuzzy,
        )
        if folder is not None:
            yield folder


def visible_dirs(names: Iterable[str]) -> list[str]:
    """The folder names to look into, sorted: no hidden or system folders."""
    return sorted(d for d in names if not d.startswith(".") and d not in SKIP_DIRS)


def rescan(
    folder: Folder, *, video_exts: list[str], sub_exts: list[str], fuzzy: bool
) -> Folder:
    """Scan folder again after renames changed its entries."""
    with os.scandir(folder.path) as it:
        entries = list(it)
    dirnames = visible_dirs(e.name for e in entries if e.is_dir())
    filenames = [e.name for e in entries if not e.is_dir()]
    return (
        scan_folder(
            folder.root,
            folder.path,
            filenames,
            dirnames,
            video_exts=video_exts,
            sub_exts=sub_exts,
            fuzzy=fuzzy,
        )
        or folder
    )


def scan_folder(
    root: Path,
    path: Path,
    filenames: list[str],
    dirnames: list[str],
    *,
    video_exts: list[str],
    sub_exts: list[str],
    fuzzy: bool,
) -> Folder | None:
    videos: dict[str, str] = {}
    # Earlier extensions in the option list win when several videos share a name.
    for ext in reversed(video_exts):
        for name in filenames:
            if name.lower().endswith("." + ext) and not name.startswith("."):
                videos[name[: -len(ext) - 1].lower()] = name
    if not videos:
        return None
    folder = Folder(root, path, sorted(filenames + dirnames), videos)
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
            log.log(
                level, "No unambiguous video for %s, skipping", rel(path / name, root)
            )
            continue
        folder.jobs.append(Job(path / name, path / video))
    return folder


def match_video(sub_stem: str, videos: dict[str, str]) -> str | None:
    """Return the video whose name prefixes the subtitle's name, longest match first.

    Longest-first keeps "Movie 2.en.srt" on "Movie 2.mkv" rather than "Movie.mkv".
    The separator check keeps "Show S01E10.srt" off "Show S01E1.mkv".
    """
    stem = sub_stem.lower()
    best: str | None = None
    for video_stem in videos:
        if not stem.startswith(video_stem):
            continue
        if len(stem) > len(video_stem) and stem[len(video_stem)] not in TAG_SEPARATORS:
            continue
        if best is None or len(video_stem) > len(best):
            best = video_stem
    return videos[best] if best is not None else None


def fuzzy_match_video(sub_stem: str, videos: dict[str, str]) -> str | None:
    """Fallback for subtitles whose name doesn't start with the video's name.

    - A subtitle naming an episode (S01E10) only considers videos naming it too.
    - One video in the folder: that's the one.
    - Several: count the subtitle's words that appear in only one video's name
      (e.g. "two", "towers", "2002" among the Lord of the Rings films). The video
      with the most such words wins, but only if it beats every other video.
    """
    sub_words = words(sub_stem)
    episodes = {w for w in sub_words if EPISODE_RE.match(w)}
    candidates = {
        stem: name
        for stem, name in videos.items()
        if not episodes or episodes & words(stem)
    }
    if not candidates:
        return None
    if len(candidates) == 1:
        return next(iter(candidates.values()))
    video_words = {stem: words(stem) for stem in candidates}
    scores = []
    for stem, ws in video_words.items():
        others = set().union(*(w for s, w in video_words.items() if s != stem))
        scores.append((len(sub_words & (ws - others)), stem))
    scores.sort(reverse=True)
    best, runner_up = scores[0][0], scores[1][0]
    if best == 0 or best == runner_up:
        return None
    return candidates[scores[0][1]]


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
                if match_video(entry, folder.videos) == video:  # poster, .nfo, …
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
        target_counts = Counter(targets)
        conflicts = sorted(
            {t for t in targets if target_counts[t] > 1 or t in claimed}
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
                rel(folder.path / video, folder.root),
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
    records: Sequence[dict[str, Any]],
    undo_file: Path,
) -> tuple[int, int]:
    """Rename on disk, carry state records along, and log an undo script.

    records: state record maps keyed by path, updated for every rename.
    Returns (renamed, failed).
    """
    undo: list[str] = []
    done = failed = 0
    try:
        for group in groups:
            for old, new in group:
                src, dst = folder.path / old, folder.path / new
                if dst.exists() and not (src.exists() and os.path.samefile(src, dst)):
                    log.warning(
                        "Not renaming %s: %s appeared in the meantime",
                        rel(src, folder.root),
                        new,
                    )
                    continue
                try:
                    os.rename(src, dst)
                except OSError as exc:
                    log.error("  could not rename %s: %s", old, exc)
                    failed += 1
                    continue
                undo.append(f"mv -n -- {shlex.quote(str(dst))} {shlex.quote(str(src))}")
                for by_path in records:
                    if str(src) in by_path:
                        by_path[str(dst)] = by_path.pop(str(src))
                log.info("  %s → %s", old, new)
                done += 1
    finally:
        if undo:
            write_undo(undo, undo_file)
    return done, failed


def write_undo(lines: list[str], undo_file: Path) -> None:
    try:
        undo_file.parent.mkdir(parents=True, exist_ok=True)
        new = not undo_file.exists()
        with undo_file.open("a") as f:
            if new:
                f.write(
                    "#!/bin/sh\n# Undo renames made by Bellyfin. Newest blocks are at "
                    "the end;\n# run blocks in reverse order to undo several runs.\n"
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


def fingerprint(path: Path) -> dict[str, int]:
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def should_process(
    record: dict[str, Any] | None,
    sub_fp: dict[str, int],
    video_fp: dict[str, int],
    retry_failed: bool,
) -> bool:
    if record is None or record.get("subtitle") != sub_fp:
        return True  # new, or the subtitle changed since we last saw it
    if record.get("status") in DONE:
        return False
    # Failed or low quality before: try again only if asked to, or the video changed.
    return retry_failed or record.get("video") != video_fp


# --------------------------------------------------------------------------- ffsubsync


def run_ffsubsync(job: Job, out: Path, options: dict[str, Any]) -> tuple[int, str]:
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
    # cwd matters: ffsubsync writes a temporary ffsubsync.log into the working directory.
    proc = tools.run(
        cmd,
        timeout=options["timeout_minutes"] * 60,
        cwd=out.parent,
        env=dict(os.environ, TQDM_DISABLE="1"),
        merge_stderr=True,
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
    try:
        shutil.copyfile(src, tmp)
        with suppress(OSError):
            shutil.copymode(dest, tmp)
        with tmp.open("rb") as f:
            os.fsync(f.fileno())
        os.replace(tmp, dest)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def process(
    job: Job, record: dict[str, Any] | None, options: dict[str, Any]
) -> Outcome:
    """Run ffsubsync on one subtitle and, if it needs shifting, rewrite it."""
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
        if outcome.status != SYNCED:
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


def report(o: Outcome, took: float) -> None:
    offset = f"{o.offset:+.2f} s" if o.offset is not None else "n/a"
    rate = (
        f", framerate ×{o.framerate:.3f}"
        if o.framerate and abs(o.framerate - 1) > FRAMERATE_EPSILON
        else ""
    )
    took_s = f"{took:.0f} s"
    if o.status == SYNCED:
        log.info("  shifted by %s%s (took %s)", offset, rate, took_s)
    elif o.status == IN_SYNC:
        log.info("  in sync, unchanged (off by %s, took %s)", offset, took_s)
    elif o.status == LOW_QUALITY:
        log.warning("  unreliable alignment, unchanged: %s", o.detail)
    else:
        log.error("  failed: %s", o.detail or "unknown error")


# --------------------------------------------------------------------------- one run


COUNT_KEYS: tuple[str, ...] = (
    SYNCED,
    IN_SYNC,
    LOW_QUALITY,
    FAILED,
    "skipped",
    "sync_planned",
    "renamed",
    "rename_planned",
    "rename_failed",
    "stripped",
    "strip_planned",
    "tracks_saved",
    "tracks_planned",
    "tracks_kept",
    "strip_skipped",
    "strip_failed",
)

# (count key, label); rows with a zero count are left out
SUMMARY_ROWS = [
    ("renamed", "files renamed"),
    ("rename_planned", "files would be renamed"),
    ("rename_failed", "files could not be renamed (see errors above)"),
    ("stripped", "MKV files stripped of image subtitles"),
    ("strip_planned", "MKV files would be stripped of image subtitles"),
    ("tracks_saved", "image subtitle tracks saved and removed"),
    ("tracks_planned", "image subtitle tracks would be saved and removed"),
    ("tracks_kept", "image subtitle tracks kept (can't be saved, see warnings)"),
    ("strip_skipped", "MKV files skipped (see warnings)"),
    ("strip_failed", "MKV files left unchanged after an error"),
    (SYNCED, "subtitles shifted"),
    ("sync_planned", "subtitles would be checked"),
    (IN_SYNC, "subtitles in sync, unchanged"),
    (LOW_QUALITY, "subtitles with unreliable alignment, unchanged"),
    (FAILED, "subtitles failed (see errors above)"),
    ("skipped", "subtitles already handled in earlier runs"),
]
# Labels that read differently in a dry run.
DRY_RUN_LABELS = {
    "tracks_kept": "image subtitle tracks would be kept (can't be saved)",
}


def summary_lines(
    counts: dict[str, int], elapsed_min: float, dry: bool, stopped_early: bool
) -> list[str]:
    head = "Finished" if not stopped_early else "Stopped early (continues next run)"
    lines = [f"{head} in {elapsed_min:.1f} min{' (dry run)' if dry else ''}"]
    rows = [
        (counts[key], DRY_RUN_LABELS.get(key, label) if dry else label)
        for key, label in SUMMARY_ROWS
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


class Run:
    """One pass over every media path, running each enabled feature per folder.

    Holds what the features share during the pass: the options, the state
    (progress from earlier runs), the result counts and the time limit.
    """

    def __init__(
        self,
        options: dict[str, Any],
        *,
        state_path: Path = STATE_FILE,
        undo_file: Path = UNDO_FILE,
        history_file: Path = HISTORY_FILE,
    ) -> None:
        self.options = options
        self.dry: bool = options["dry_run"]
        self.state_path = state_path
        self.undo_file = undo_file
        self.history_file = history_file
        self.state = load_state(state_path)
        self.counts = dict.fromkeys(COUNT_KEYS, 0)
        self.started = time.monotonic()
        minutes = options["max_runtime_minutes"]
        self.deadline = self.started + minutes * 60 if minutes else None
        self.stopped_early = False

    def execute(self) -> dict[str, int]:
        """Run every enabled feature over the library; returns the counts."""
        features = [
            name
            for key, name in (
                ("rename_files", "file renaming"),
                ("strip_image_subtitles", "image subtitle removal"),
                ("sync_subtitles", "subtitle sync"),
            )
            if self.options[key]
        ]
        log.info(
            "Run started: %s%s",
            ", ".join(features) or "no features enabled",
            " (dry run: changes are only logged)" if self.dry else "",
        )
        with suppress(tools.Stopped):  # a tool was killed; its file is unchanged
            for root in self.options["media_paths"] if features else []:
                if self.out_of_time():
                    break
                self.scan_root(Path(root))

        elapsed = (time.monotonic() - self.started) / 60
        stopped = self.stopped_early or tools.STOP.is_set()
        for line in summary_lines(self.counts, elapsed, self.dry, stopped):
            log.info(line)
        self.write_history(elapsed, stopped)
        return self.counts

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
        return any(fnmatch(str(path), p) for p in self.options["exclude"])

    @contextmanager
    def guard(self, path: Path, root: Path, count_key: str) -> Iterator[None]:
        """Log an unexpected error with one file, count it, and carry on."""
        try:
            yield
        except Exception:
            log.exception("Unexpected error with %s; skipping it", rel(path, root))
            self.counts[count_key] += 1

    def scan_root(self, root: Path) -> None:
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
            if self.out_of_time():
                return
            self.process_folder(folder)

    def process_folder(self, folder: Folder) -> None:
        if not self.dry:
            self.remove_leftovers(folder)
        # A folder with any excluded entry is never renamed.
        if self.options["rename_files"] and not any(
            self.excluded(folder.path / e) for e in folder.entries
        ):
            with self.guard(folder.path, folder.root, "rename_failed"):
                folder = self.tidy_names(folder)
        if self.options["strip_image_subtitles"]:
            self.strip_folder(folder)
        if self.options["sync_subtitles"]:
            for job in folder.jobs:
                if self.out_of_time():
                    return
                if not self.excluded(job.subtitle):
                    with self.guard(job.subtitle, folder.root, FAILED):
                        self.sync_one(job, folder.root)

    def remove_leftovers(self, folder: Folder) -> None:
        """Remove temp files left by a run that was killed while writing them."""
        for entry in folder.entries:
            if entry.startswith(".") and entry.endswith(
                (strip.TMP_MKV_SUFFIX, TMP_SUFFIX)
            ):
                path = folder.path / entry
                log.info("Removing leftover temp file %s", rel(path, folder.root))
                try:
                    path.unlink()
                except OSError as exc:
                    log.warning("  could not remove it: %s", exc)

    # ----------------------------------------------------------------- renaming

    def tidy_names(self, folder: Folder) -> Folder:
        groups = plan_renames(folder, self.options["untagged_language"])
        if not groups:
            return folder
        if self.dry:
            log.info("Would rename in %s:", rel(folder.path, folder.root))
            for group in groups:
                for old, new in group:
                    log.info("  %s → %s", old, new)
                self.counts["rename_planned"] += len(group)
            return folder
        log.info("Renamed in %s:", rel(folder.path, folder.root))
        done, failed = apply_renames(
            folder, groups, (self.state["files"], self.state["mkv"]), self.undo_file
        )
        self.counts["renamed"] += done
        self.counts["rename_failed"] += failed
        save_state(self.state, self.state_path)
        return rescan(
            folder,
            video_exts=self.options["video_extensions"],
            sub_exts=self.options["subtitle_extensions"],
            fuzzy=self.options["fuzzy_matching"],
        )

    # ----------------------------------------------------------------- subtitle sync

    def sync_one(self, job: Job, root: Path) -> None:
        files = self.state["files"]
        key = str(job.subtitle)
        record = files.get(key)
        sub_fp, video_fp = fingerprint(job.subtitle), fingerprint(job.video)
        if not should_process(record, sub_fp, video_fp, self.options["retry_failed"]):
            self.counts["skipped"] += 1
            return
        if self.dry:
            # Fast dry run: list what would be checked instead of running ffsubsync.
            if record is None:
                reason = "new"
            elif record.get("subtitle") != sub_fp:
                reason = "changed since last check"
            else:
                reason = "retry"
            log.info("Would check %s (%s)", rel(job.subtitle, root), reason)
            self.counts["sync_planned"] += 1
            return
        log.info("Checking %s", rel(job.subtitle, root))
        t0 = time.monotonic()
        outcome = process(job, record, self.options)
        self.counts[outcome.status] += 1
        report(outcome, time.monotonic() - t0)
        files[key] = {
            "status": outcome.status,
            "offset": outcome.offset,
            "framerate": outcome.framerate,
            "detail": outcome.detail[:500],
            "subtitle": fingerprint(job.subtitle),  # after any rewrite
            "video": video_fp,
            "updated": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        save_state(self.state, self.state_path)

    # ----------------------------------------------------------------- image subtitles

    def strip_folder(self, folder: Folder) -> None:
        """Remove image subtitle tracks from the MKVs in one folder."""
        for video in sorted(folder.videos.values()):
            if not video.lower().endswith(".mkv"):
                continue
            if self.out_of_time():
                return
            mkv = folder.path / video
            if not self.excluded(mkv):
                with self.guard(mkv, folder.root, "strip_failed"):
                    self.strip_mkv(mkv, folder.root)

    def strip_mkv(self, mkv: Path, root: Path) -> None:
        record = self.state["mkv"].get(str(mkv))
        if (
            record
            and record.get("fingerprint") == fingerprint(mkv)
            and record.get("status") in STRIP_DONE
        ):
            return
        location = self.options["image_subtitle_location"]
        try:
            plan = strip.plan_for(
                mkv, root, location, self.options["untagged_language"]
            )
        except (strip.StripError, subprocess.TimeoutExpired) as exc:
            log.error("Could not inspect %s: %s", rel(mkv, root), exc)
            self.counts["strip_failed"] += 1
            return
        if plan is None:
            self.remember_mkv(mkv, "clean")
            return
        if self.dry:
            self.log_strip_plan(plan, root)
            return

        if not plan.candidates:
            for track in plan.unextractable:
                log.warning(
                    "Keeping %s in %s: mkvextract can't save this format",
                    track.describe(),
                    rel(mkv, root),
                )
            self.counts["tracks_kept"] += len(plan.tracks)
            self.remember_mkv(mkv, "kept", kept=len(plan.tracks))
            return
        if mkv.stat().st_nlink > 1:
            log.warning(
                "Skipping %s: it is hard-linked; replacing it would break the link "
                "and use the space twice",
                rel(mkv, root),
            )
            self.counts["strip_skipped"] += 1
            return
        enough, detail = strip.free_space_ok(mkv)
        if not enough:
            log.warning(
                "Skipping %s: not enough free space (%s)", rel(mkv, root), detail
            )
            self.counts["strip_skipped"] += 1
            return

        log.info("Removing image subtitles from %s", rel(mkv, root))
        if location == "archive":
            strip.ensure_archive_marker(root)
        t0 = time.monotonic()
        try:
            result = strip.apply(plan, STRIP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            log.error(
                "  left unchanged: timed out after %d min", STRIP_TIMEOUT_SECONDS // 60
            )
            self.counts["strip_failed"] += 1
            return
        except (strip.StripError, OSError) as exc:
            log.error("  left unchanged: %s", exc)
            self.counts["strip_failed"] += 1
            return
        if result.status == "skipped":
            log.warning("  left unchanged: %s", result.detail)
            self.counts["strip_skipped"] += 1
            self.remember_mkv(mkv, "unreadable", detail=result.detail)
        elif result.status == "kept":
            self.counts["tracks_kept"] += result.kept
            self.remember_mkv(mkv, "kept", kept=result.kept)
        else:
            log.info(
                "  done: %d track(s) removed%s (took %.0f s)",
                result.saved,
                f", {result.kept} kept" if result.kept else "",
                time.monotonic() - t0,
            )
            self.counts["stripped"] += 1
            self.counts["tracks_saved"] += result.saved
            self.counts["tracks_kept"] += result.kept
            self.remember_mkv(
                mkv,
                "stripped" if not result.kept else "kept",
                saved=result.saved,
                kept=result.kept,
            )

    def log_strip_plan(self, plan: strip.Plan, root: Path) -> None:
        log.info("Would remove image subtitles from %s:", rel(plan.mkv, root))
        for track in plan.tracks:
            if track.id in plan.candidates:
                log.info(
                    "  %s → %s", track.describe(), strip.shown(plan.preview(track.id))
                )
                self.counts["tracks_planned"] += 1
            else:
                log.info("  %s: would be kept (can't be saved)", track.describe())
                self.counts["tracks_kept"] += 1
        if plan.candidates:
            self.counts["strip_planned"] += 1

    def remember_mkv(self, mkv: Path, status: str, **extra: Any) -> None:
        """Record an MKV's result, so it isn't looked at again while unchanged."""
        if self.dry:
            return
        self.state["mkv"][str(mkv)] = {
            "status": status,
            "fingerprint": fingerprint(mkv),
            **extra,
            "updated": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        save_state(self.state, self.state_path)

    # ----------------------------------------------------------------- history

    def write_history(self, elapsed_min: float, stopped_early: bool) -> None:
        """Append a one-line run summary that survives app restarts (newest last)."""
        c = self.counts
        if self.dry:
            parts = [
                f"{c['rename_planned']} would be renamed",
                f"{c['strip_planned']} MKVs would be stripped",
                f"{c['sync_planned']} subtitles would be checked",
            ]
        else:
            failed = c[FAILED] + c["strip_failed"] + c["rename_failed"]
            parts = [
                f"{c['renamed']} renamed",
                f"{c['stripped']} MKVs stripped",
                f"{c[SYNCED]} shifted",
                f"{c[IN_SYNC]} in sync",
                f"{c[LOW_QUALITY]} unreliable",
                f"{failed} failed",
                f"{c['skipped']} already handled",
            ]
        flags = (" [dry run]" if self.dry else "") + (
            " [stopped early]" if stopped_early else ""
        )
        line = (
            f"{datetime.now().strftime('%Y-%m-%d %H:%M')}  {elapsed_min:6.1f} min  "
            + " · ".join(parts)
            + flags
        )
        path = self.history_file
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            old = path.read_text().splitlines() if path.exists() else []
            path.write_text("\n".join((old + [line])[-HISTORY_MAX_LINES:]) + "\n")
        except OSError as exc:
            log.warning("Could not write run history to %s: %s", path, exc)


# --------------------------------------------------------------------------- main loop


def missing_tools(options: dict[str, Any]) -> list[str]:
    """One line per external tool an enabled feature needs but can't find."""
    needed: list[tuple[str, str]] = []
    if options["sync_subtitles"]:
        needed.append((FFSUBSYNC, "Subtitle sync"))
        # ffsubsync reads the audio with ffmpeg, from PATH unless told otherwise.
        if "--ffmpeg-path" not in (options.get("extra_args") or ""):
            needed.append(("ffmpeg", "Subtitle sync (ffsubsync reads audio with it)"))
    if options["strip_image_subtitles"]:
        needed += [
            (tool, "Image subtitle removal")
            for tool in (strip.MKVMERGE, strip.MKVEXTRACT, strip.FFPROBE)
        ]
    return [
        f"{tool} not found; {feature} needs it"
        for tool, feature in needed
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
    except (OSError, json.JSONDecodeError) as exc:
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
