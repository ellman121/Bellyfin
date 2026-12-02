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

1. Bump `version` in `bellyfin/config.yaml` and add a matching `## X.Y.Z`
   section at the top of `bellyfin/CHANGELOG.md`.
2. Push to `main`. The [workflow](.github/workflows/release.yaml) runs the
   tests, builds the images for both architectures, pushes them to GitHub
   Container Registry and creates the GitHub release `vX.Y.Z` with that
   changelog section.
3. Home Assistant offers the update once the workflow has finished.

## Development

```sh
python3 -m unittest discover -s tests -v   # fake ffsubsync; real MKVToolNix + ffmpeg if installed
python3 tests/e2e.py --shift 3             # real ffsubsync + ffmpeg + espeak-ng
python3 tests/check_config.py              # settings consistent across files
```

To try unreleased changes on a device, copy the `bellyfin` folder into Home
Assistant's `local_apps` folder and delete the `image:` line from its
`config.yaml`, so Home Assistant builds it locally instead of pulling a
released image.

## Licence

MIT
