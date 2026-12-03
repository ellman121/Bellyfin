# Changelog

## Unreleased

- **Errors no longer stop the app**: an unexpected problem with one file is
  logged and counted as failed, and the run carries on with the next file.
  A run that fails as a whole is tried again at the next run time.
- **Stopping is quick**: the tool working on a file is stopped and that file is
  left unchanged; the next run starts it again. Temp files left behind by an
  earlier forced stop are cleaned up. A subtitle sync that times out no longer
  leaves ffmpeg running.
- **Untagged language** accepts three-letter codes such as `eng` and converts
  them; values that aren't a language code fall back to `en` with an error in
  the log.
- `it` and `he` in subtitle names are no longer read as Italian and Hebrew
  (they're everyday English words, like `no` and `hi`); `ita`/`italian` and
  `heb`/`hebrew` still are.
- Files that couldn't be renamed are counted in the run summary.
- **Clearer startup errors**: every missing tool is listed with the feature
  that needs it (ffmpeg, which subtitle sync needs, is now checked too), and an
  older Python gets a clear message instead of a crash.

## 0.4.0

- **Image subtitle removal** (new, off by default): PGS and VobSub tracks are
  saved to `.sup` / `.idx`+`.sub` files and removed from MKVs by remuxing with
  MKVToolNix; nothing is re-encoded. The MKV is replaced only after the new
  file passes checks (tracks, flags, duration, chapters, attachments, ffprobe
  track count). Tracks that can't be saved (DVB) stay. Saved tracks go to a
  `.bellyfin-subs` archive Jellyfin ignores, or next to the video.
- **Built-in schedule**: Bellyfin stays running and starts runs at daily times
  (default 03:30) and, optionally, when the app starts. The Home Assistant
  automation is no longer needed; remove it.
- **Settings in sections**: Schedule, Library, File renaming, Subtitle sync,
  Image subtitle removal, Advanced. Settings from 0.3.x don't carry over into
  the sections: set the media paths (and anything else you changed) again
  after updating.
- **Faster dry run**: subtitle sync lists what it would check instead of
  running ffsubsync.

## 0.3.2

- Clearer logs: version on start, paths relative to the media folder, one
  result line per subtitle, and a summary block listing only non-zero counts
  ("in sync, unchanged" instead of "already in sync").
- `run-history.log` in the app's config folder keeps a one-line summary per run.

## 0.3.1

- Folders containing a `.ignore` file are skipped with all their subfolders,
  matching Jellyfin.

## 0.3.0

- Renamed the project to Bellyfin (slug `bellyfin`): it now tidies file names
  as well as syncing subtitles.
- One switch for everything: `dry_run` (now on by default) covers renames and
  syncs. `rename_mode` is replaced by `rename_files` (on/off).

## 0.2.0

- Renaming (`rename_mode`, default `plan`): videos become `Title (Year).ext`
  (release noise like `dvdrip`/`1080p` dropped, editions such as `Extended`
  kept), sidecar files follow the video, and subtitles become `Title (Year).srt`,
  or `Title (Year).ja.srt` etc. for languages other than `untagged_language`.
  Episodes (S01E02) keep their video name. Every applied rename is recorded in
  `undo-renames.sh` in the app's config folder.

## 0.1.2

- Fuzzy matching (on by default): a subtitle whose name doesn't start with the
  video's name is paired with the folder's only video, or with the video it
  shares distinctive words with. Ambiguous cases are skipped and logged.

## 0.1.1

- Match subtitles by video-name prefix, so tags like `[Eng][Subs]`,
  ` - English` and `_eng` are recognised, not only `.en`.
- Docs: clarify what `nice`/`ionice` can and cannot do inside a container.

## 0.1.0

- First version: one-shot pass over media folders, ffsubsync-based alignment,
  resumable state, backups, dry run, low-quality guard, runtime limit.
