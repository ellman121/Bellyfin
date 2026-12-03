"""The state file: what earlier runs did, so later runs skip finished files.

Subtitle records live under "files", MKV records under "mkv", each keyed by
path. A record holds the file's fingerprint (size and modification time), so a
file that changed since is looked at again.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from typing import Any

log = logging.getLogger("bellyfin")

STATE_FILE = Path(os.environ.get("BELLYFIN_STATE_FILE", "/data/state.json"))
STATE_VERSION = 1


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


def fingerprint(path: Path) -> dict[str, int]:
    st = path.stat()
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}
