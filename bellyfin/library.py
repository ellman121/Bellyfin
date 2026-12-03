"""Finding work in the media library: folders with videos, and which subtitle
belongs to which video.

Shared by every feature: the coordinator walks the library once and hands each
folder to the enabled features in turn.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from naming import EPISODE_RE, words

log = logging.getLogger("bellyfin")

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
# A subtitle belongs to a video when its name starts with the video's name followed
# by one of these characters (or nothing), the same rule Jellyfin uses. That covers
# "Movie.en.srt", "Movie.de.forced.srt", "Movie[Eng][Subs].srt", "Movie - English.srt".
TAG_SEPARATORS = frozenset(".-_ [(")
# Subtitle sync saves the original subtitle under this suffix; renaming moves
# the backup along with its subtitle, and discovery never treats it as one.
BACKUP_SUFFIX = ".orig"


def rel(path: Path, root: Path | None) -> str:
    """path relative to root (the media path being scanned), for log lines."""
    if root is not None and path.is_relative_to(root):
        return str(path.relative_to(root)) or "."
    return str(path)


@dataclass
class Job:
    """One external subtitle and the video it belongs to."""

    subtitle: Path
    video: Path


@dataclass
class Folder:
    """A folder with at least one video, as the features see it."""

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


def remove_leftovers(folder: Folder, suffix: str) -> None:
    """Remove hidden temp files ending in suffix, left by a run that was killed
    while writing them."""
    for entry in folder.entries:
        if entry.startswith(".") and entry.endswith(suffix):
            path = folder.path / entry
            log.info("Removing leftover temp file %s", rel(path, folder.root))
            try:
                path.unlink()
            except OSError as exc:
                log.warning("  could not remove it: %s", exc)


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
