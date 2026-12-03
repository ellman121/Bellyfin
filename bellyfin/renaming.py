"""File renaming: tidies video names to "Title (Year).ext", and renames each
video's subtitles and sidecar files (posters, .nfo, trickplay) to match.

The name rules themselves are in naming.py. Every rename is recorded in an
undo script, and state records follow their files to the new names.
"""

from __future__ import annotations

import logging
import os
import shlex
from collections import Counter, defaultdict
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from library import BACKUP_SUFFIX, Folder, match_video, rel, rescan
from naming import clean_video_stem, subtitle_name, subtitle_tags
from state import save_state
from summary import SummaryRow

if TYPE_CHECKING:
    from bellyfin import Run

log = logging.getLogger("bellyfin")

# Mapped from the app's config folder, so it's reachable over Samba/SSH.
UNDO_FILE = Path(os.environ.get("BELLYFIN_UNDO_FILE", "/config/undo-renames.sh"))


class Renaming:
    """The file renaming feature."""

    name: str = "File renaming"
    option: str = "rename_files"
    failure_key: str = "rename_failed"
    summary_rows: Sequence[SummaryRow] = (
        SummaryRow("renamed", "files renamed"),
        SummaryRow("rename_planned", "files would be renamed"),
        SummaryRow("rename_failed", "files could not be renamed (see errors above)"),
    )

    def __init__(self, undo_file: Path = UNDO_FILE) -> None:
        self.undo_file = undo_file

    def required_tools(self, options: dict[str, Any]) -> list[tuple[str, str]]:
        return []

    def history_parts(self, counts: dict[str, int], dry: bool) -> list[str]:
        if dry:
            return [f"{counts['rename_planned']} would be renamed"]
        return [f"{counts['renamed']} renamed"]

    def process(self, run: Run, folder: Folder) -> Folder:
        """Rename what needs tidying in one folder; returns the folder as it is
        afterwards, for the features that run next."""
        # A folder with any excluded entry is never renamed.
        if any(run.excluded(folder.path / e) for e in folder.entries):
            return folder
        groups = plan_renames(folder, run.options["untagged_language"])
        if not groups:
            return folder
        if run.dry:
            log.info("Would rename in %s:", rel(folder.path, folder.root))
            for group in groups:
                for old, new in group:
                    log.info("  %s → %s", old, new)
                run.counts["rename_planned"] += len(group)
            return folder
        log.info("Renamed in %s:", rel(folder.path, folder.root))
        done, failed = apply_renames(
            folder, groups, (run.state["files"], run.state["mkv"]), self.undo_file
        )
        run.counts["renamed"] += done
        run.counts["rename_failed"] += failed
        save_state(run.state, run.state_path)
        return rescan(
            folder,
            video_exts=run.options["video_extensions"],
            sub_exts=run.options["subtitle_extensions"],
            fuzzy=run.options["fuzzy_matching"],
        )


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
