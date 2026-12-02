#!/usr/bin/env python3
"""Check that every setting appears consistently in config.yaml (options and
schema), translations/en.yaml and bellyfin.py, and that the release metadata
points at the same repository. Exits non-zero on any mismatch."""

import importlib.util
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "bellyfin"
sys.path.insert(0, str(APP))
spec = importlib.util.spec_from_file_location("bellyfin", APP / "bellyfin.py")
bellyfin = importlib.util.module_from_spec(spec)
sys.modules["bellyfin"] = bellyfin
spec.loader.exec_module(bellyfin)

config = yaml.safe_load((APP / "config.yaml").read_text())
fields = yaml.safe_load((APP / "translations" / "en.yaml").read_text())["configuration"]
repo = yaml.safe_load((ROOT / "repository.yaml").read_text())
errors = []

for key, (section, name) in bellyfin.OPTION_SECTIONS.items():
    if name not in config["options"].get(section, {}):
        errors.append(f"{section}.{name}: missing from options")
    elif config["options"][section][name] != bellyfin.DEFAULTS[key]:
        errors.append(f"{section}.{name}: default differs from DEFAULTS[{key!r}]")
    if name not in config["schema"].get(section, {}):
        errors.append(f"{section}.{name}: missing from schema")
    if name not in fields.get(section, {}).get("fields", {}):
        errors.append(f"{section}.{name}: missing from translations")
count = sum(len(v) for v in config["options"].values())
if count != len(bellyfin.OPTION_SECTIONS) or set(bellyfin.DEFAULTS) != set(
    bellyfin.OPTION_SECTIONS
):
    errors.append("options, OPTION_SECTIONS and DEFAULTS don't list the same settings")
if config["url"].rstrip("/").lower() != repo["url"].rstrip("/").lower():
    errors.append("config.yaml url and repository.yaml url differ")
changelog = (APP / "CHANGELOG.md").read_text()
if f"## {config['version']}\n" not in changelog:
    errors.append(f"CHANGELOG.md has no section for {config['version']}")

print("\n".join(errors) or f"OK: {count} settings, version {config['version']}")
sys.exit(1 if errors else 0)
