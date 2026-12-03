# Bellyfin

A Home Assistant app (formerly add-on) that keeps a self-hosted Jellyfin
library tidy, on its own daily schedule:

- renames videos to `Title (Year).ext` with matching subtitle and sidecar names,
- removes image-based subtitle tracks (PGS, VobSub) from MKVs after saving them,
  so clients that can't show them don't force a transcode,
- aligns external subtitles to the speech in the video with
  [ffsubsync](https://github.com/smacke/ffsubsync).

See [bellyfin/DOCS.md](bellyfin/DOCS.md) for how it works and every setting.

> **Experimental.** Bellyfin renames and rewrites files in your media library.
> Dry run is on by default; read the log before turning it off, and keep
> backups of anything you can't replace.

## Install

1. In Home Assistant, go to **Settings → Apps → Install app**, open the **⋮**
   menu, choose **Repositories** and add `https://github.com/ellman121/Bellyfin`.
2. Install **Bellyfin**. Images are prebuilt for `aarch64` (e.g. Raspberry Pi 4/5)
   and `amd64`, so nothing is compiled on your device.
3. On the **Configuration** tab, under **Library**, set the media paths
   (e.g. `/media/movies`). Dry run (under **Schedule**) is on, so nothing
   changes yet.
4. Start it and read the **Log** tab. When the planned changes look right, turn
   dry run off. Bellyfin then runs at the daily times under **Schedule**.

Updates appear in Home Assistant like any other app update.

## Releasing

1. Optional: write release notes under a `## Unreleased` heading at the top of
   `bellyfin/CHANGELOG.md`. Without one, the notes are the commit subjects
   since the last release.
2. On GitHub, open **Actions → Release → Run workflow**, pick **patch**,
   **minor** or **major**, and run it.

The [workflow](.github/workflows/release.yaml) tests `main`, builds and pushes
the images for the new version, then commits the version bump and changelog
to `main`, tags it `vX.Y.Z` and creates the GitHub release. Home Assistant
offers the update once it has finished (roughly 15 minutes).

Bumping `version` in `bellyfin/config.yaml` by hand and pushing to `main` also
releases, via [CI](.github/workflows/ci.yaml); add a matching changelog section
first.

## Development

```sh
pyenv install 3.12                    # the version in .python-version, as in Docker and CI
pip install -r requirements-dev.txt   # ffsubsync, ruff, pyright, pyyaml (as in CI)
make test                             # everything CI runs
make check                            # the same without the slow end-to-end tests
make                                  # list every target (lint, types, unit, e2e, format, …)
```

The end-to-end tests also need ffmpeg and espeak-ng, and the image subtitle
tests need MKVToolNix (they're skipped without it): `brew install ffmpeg
espeak-ng mkvtoolnix`.

### Code layout

`bellyfin/bellyfin.py` only coordinates: it starts runs on schedule, walks the
library and hands each folder to every enabled feature in turn (its `FEATURES`
list). Each feature lives in its own module, as a class with the same shape.

| Module | What's in it |
|---|---|
| `bellyfin.py` | Entry point, schedule, startup checks, the `Run` coordinator |
| `renaming.py` | **File renaming**: tidy names, undo script |
| `image_subtitles.py` | **Image subtitle removal**: which MKVs, and the save/remux/verify engine |
| `subtitle_sync.py` | **Subtitle sync**: running ffsubsync and reading its result, backups |
| `library.py` | Finding folders with videos, pairing subtitles with videos |
| `naming.py` | Name rules: clean video names, subtitle names, languages |
| `options.py` | Settings, their defaults and sections |
| `state.py` | The state file of what earlier runs did |
| `summary.py` | The summary block in the log and `run-history.log` |
| `tools.py` | Running external tools at low priority; stopping promptly |

To add a feature, write a module with a class like the ones above and add it to
`FEATURES`.

To try unreleased changes on a device, copy the `bellyfin` folder into Home
Assistant's `local_apps` folder and delete the `image:` line from its
`config.yaml`, so Home Assistant builds it locally instead of pulling a
released image.

## Licence

MIT
