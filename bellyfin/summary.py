"""The end-of-run summary: the block in the log and the line in run-history.log.

Each feature declares its own counters and labels (its summary_rows) and its
part of the history line; this module only formats what they provide.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

log = logging.getLogger("bellyfin")

# Mapped from the app's config folder, so it's reachable over Samba/SSH.
HISTORY_FILE = Path(os.environ.get("BELLYFIN_HISTORY_FILE", "/config/run-history.log"))
HISTORY_MAX_LINES = 1000


@dataclass(frozen=True)
class SummaryRow:
    """One line of the summary block; it's left out while its count is zero."""

    key: str  # the counter
    label: str
    dry_label: str | None = None  # if it reads differently in a dry run


def summary_lines(
    rows: Sequence[SummaryRow],
    counts: dict[str, int],
    elapsed_min: float,
    dry: bool,
    stopped_early: bool,
) -> list[str]:
    head = "Finished" if not stopped_early else "Stopped early (continues next run)"
    lines = [f"{head} in {elapsed_min:.1f} min{' (dry run)' if dry else ''}"]
    shown = [
        (counts[row.key], (row.dry_label or row.label) if dry else row.label)
        for row in rows
        if counts.get(row.key)
    ]
    if not shown:
        lines.append("  nothing to do")
    width = max((len(str(n)) for n, _ in shown), default=1)
    lines += [f"  {n:>{width}} {label}" for n, label in shown]
    if dry:
        lines.append(
            "Nothing was changed. Turn off dry run to apply the changes above."
        )
    return lines


def write_history(
    parts: Sequence[str],
    elapsed_min: float,
    dry: bool,
    stopped_early: bool,
    path: Path = HISTORY_FILE,
) -> None:
    """Append a one-line run summary that survives app restarts (newest last)."""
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
