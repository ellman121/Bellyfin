"""Subtitle sync: aligns external subtitles to the speech in their video with
ffsubsync, and rewrites a subtitle only when it's off by enough to matter.

ffsubsync's log is the source of truth for what happened (it exits 0 even when
it fails). Results are recorded per subtitle, so a subtitle is checked again
only when it or its video changes, or a failed one is retried on request.
"""

from __future__ import annotations

import logging
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import tools
from library import BACKUP_SUFFIX, Folder, Job, rel, remove_leftovers
from state import fingerprint, save_state
from summary import SummaryRow

if TYPE_CHECKING:
    from bellyfin import Run

log = logging.getLogger("bellyfin")

FFSUBSYNC = os.environ.get("BELLYFIN_FFSUBSYNC", "ffsubsync")
TMP_SUFFIX = ".bellyfin-tmp"
# A framerate scale this close to 1.0 counts as "no framerate change".
FRAMERATE_EPSILON = 0.0005

OFFSET_RE = re.compile(r"offset seconds:\s*(-?\d+(?:\.\d+)?)")
FRAMERATE_RE = re.compile(r"framerate scale factor:\s*(\d+(?:\.\d+)?)")
LOW_QUALITY_RE = re.compile(r"low-quality alignment \(([^)]*)\)")

# Outcomes. DONE statuses are never retried while the file is unchanged.
SYNCED = "synced"  # subtitle rewritten with corrected timing
IN_SYNC = "in_sync"  # offset below threshold, file left untouched
LOW_QUALITY = "low_quality"  # alignment untrustworthy, file left untouched
FAILED = "failed"  # ffsubsync errored or timed out
DONE = frozenset({SYNCED, IN_SYNC})


@dataclass
class Outcome:
    status: str
    offset: float | None = None
    framerate: float | None = None
    detail: str = ""


class SubtitleSync:
    """The subtitle sync feature."""

    name: str = "Subtitle sync"
    option: str = "sync_subtitles"
    failure_key: str = FAILED
    summary_rows: Sequence[SummaryRow] = (
        SummaryRow(SYNCED, "subtitles shifted"),
        SummaryRow("sync_planned", "subtitles would be checked"),
        SummaryRow(IN_SYNC, "subtitles in sync, unchanged"),
        SummaryRow(LOW_QUALITY, "subtitles with unreliable alignment, unchanged"),
        SummaryRow(FAILED, "subtitles failed (see errors above)"),
        SummaryRow("skipped", "subtitles already handled in earlier runs"),
    )

    def required_tools(self, options: dict[str, Any]) -> list[tuple[str, str]]:
        needed = [(FFSUBSYNC, "")]
        # ffsubsync reads the audio with ffmpeg, from PATH unless told otherwise.
        if "--ffmpeg-path" not in (options.get("extra_args") or ""):
            needed.append(("ffmpeg", "ffsubsync reads audio with it"))
        return needed

    def history_parts(self, counts: dict[str, int], dry: bool) -> list[str]:
        if dry:
            return [f"{counts['sync_planned']} subtitles would be checked"]
        return [
            f"{counts[SYNCED]} shifted",
            f"{counts[IN_SYNC]} in sync",
            f"{counts[LOW_QUALITY]} unreliable",
            f"{counts['skipped']} already handled",
        ]

    def process(self, run: Run, folder: Folder) -> Folder:
        """Check every subtitle in one folder."""
        if not run.dry:
            remove_leftovers(folder, TMP_SUFFIX)
        for job in folder.jobs:
            if run.out_of_time():
                break
            if not run.excluded(job.subtitle):
                with run.guard(job.subtitle, folder.root, FAILED):
                    self.sync_one(run, job, folder.root)
        return folder

    def sync_one(self, run: Run, job: Job, root: Path) -> None:
        files = run.state["files"]
        key = str(job.subtitle)
        record = files.get(key)
        sub_fp, video_fp = fingerprint(job.subtitle), fingerprint(job.video)
        if not should_process(record, sub_fp, video_fp, run.options["retry_failed"]):
            run.counts["skipped"] += 1
            return
        if run.dry:
            # Fast dry run: list what would be checked instead of running ffsubsync.
            if record is None:
                reason = "new"
            elif record.get("subtitle") != sub_fp:
                reason = "changed since last check"
            else:
                reason = "retry"
            log.info("Would check %s (%s)", rel(job.subtitle, root), reason)
            run.counts["sync_planned"] += 1
            return
        log.info("Checking %s", rel(job.subtitle, root))
        t0 = time.monotonic()
        outcome = align(job, record, run.options)
        run.counts[outcome.status] += 1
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
        save_state(run.state, run.state_path)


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


def align(job: Job, record: dict[str, Any] | None, options: dict[str, Any]) -> Outcome:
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
