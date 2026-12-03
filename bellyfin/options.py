"""The app's settings: defaults, and reading them from Home Assistant's file.

The settings page groups the settings into sections; inside the app each one
has a flat internal name (OPTION_SECTIONS maps between the two).
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from naming import LANGUAGE_ALIASES

log = logging.getLogger("bellyfin")

OPTIONS_FILE = Path(os.environ.get("BELLYFIN_OPTIONS_FILE", "/data/options.json"))

# Internal (flat) option names and their defaults.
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
# Internal name -> (section, name) on the settings page.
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
