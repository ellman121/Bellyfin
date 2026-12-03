#!/usr/bin/env python3
"""Work out the next Bellyfin version and update config.yaml and CHANGELOG.md.

    bump.py patch|minor|major [--write]

Without --write it only prints what would happen (used to pick the version
before images are built). With --write it edits the two files.

Release notes come from a "## Unreleased" section at the top of the changelog
if there is one with content; otherwise they're generated from the commit
subjects since the last release tag. With neither, there's nothing to release.

Writes version=X.Y.Z to $GITHUB_OUTPUT when that's set.
"""

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "bellyfin" / "config.yaml"
CHANGELOG = ROOT / "bellyfin" / "CHANGELOG.md"
VERSION_RE = re.compile(r'^version:\s*"?(\d+)\.(\d+)\.(\d+)"?\s*$', re.MULTILINE)
UNRELEASED_RE = re.compile(
    r"^## Unreleased[ \t]*\n(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL
)


def fail(message: str) -> NoReturn:
    print(f"::error::{message}")
    sys.exit(1)


def next_version(current: tuple[int, int, int], part: str) -> str:
    major, minor, patch = current
    if part == "major":
        return f"{major + 1}.0.0"
    if part == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def commit_notes(since_tag: str) -> str:
    """Bullet list of commit subjects since the tag (or all, if it's missing)."""
    tags = subprocess.run(
        ["git", "tag", "-l", since_tag],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=False,
    ).stdout.strip()
    span = [f"{since_tag}..HEAD"] if tags else ["HEAD"]
    subjects = subprocess.run(
        ["git", "log", "--no-merges", "--format=%s", *span],
        capture_output=True,
        text=True,
        cwd=ROOT,
        check=True,
    ).stdout
    lines = [
        s for s in subjects.splitlines() if s.strip() and not s.startswith("Release v")
    ]
    return "".join(f"- {s}\n" for s in lines)


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in ("patch", "minor", "major"):
        fail("usage: bump.py patch|minor|major [--write]")
    part, write = sys.argv[1], "--write" in sys.argv[2:]

    config = CONFIG.read_text()
    match = VERSION_RE.search(config)
    if not match:
        fail(f"no version line in {CONFIG}")
    major, minor, patch = (int(x) for x in match.groups())
    current = (major, minor, patch)
    old = ".".join(map(str, current))
    new = next_version(current, part)

    changelog = CHANGELOG.read_text()
    unreleased = UNRELEASED_RE.search(changelog)
    if unreleased and unreleased.group(1).strip():
        notes = unreleased.group(1).strip() + "\n"
        changelog = (
            changelog[: unreleased.start()]
            + f"## {new}\n\n{notes}\n"
            + changelog[unreleased.end() :]
        )
        source = "the Unreleased section of CHANGELOG.md"
    else:
        notes = commit_notes(f"v{old}")
        if not notes:
            fail(f"Nothing to release: no Unreleased notes and no commits since v{old}")
        if unreleased:  # empty Unreleased heading: drop it
            changelog = changelog[: unreleased.start()] + changelog[unreleased.end() :]
        heading = "# Changelog\n"
        if not changelog.startswith(heading):
            fail("CHANGELOG.md must start with '# Changelog'")
        changelog = heading + f"\n## {new}\n\n{notes}" + changelog[len(heading) :]
        source = f"commits since v{old}"

    print(f"{old} → {new} ({part}); notes from {source}:\n{notes}")
    if write:
        CONFIG.write_text(VERSION_RE.sub(f'version: "{new}"', config, count=1))
        CHANGELOG.write_text(re.sub(r"\n{3,}", "\n\n", changelog))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as out:
            out.write(f"version={new}\n")


if __name__ == "__main__":
    main()
