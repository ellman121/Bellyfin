# Bellyfin

Keeps a Jellyfin library tidy. Bellyfin stays running and starts a run at the
times you set under **Schedule**. Each run goes through your library folder by
folder and, for every feature that's enabled:

1. **File renaming**: videos become `Title (Year).ext`; subtitles, posters and
   other sidecar files are renamed to match.
2. **Image subtitle removal** (off by default): removes PGS and VobSub tracks
   from MKV files after saving them to files, so clients that can't show them
   don't make Jellyfin transcode the video.
3. **Subtitle sync**: aligns external subtitles that appear too early or too
   late to the speech in the video with
   [ffsubsync](https://github.com/smacke/ffsubsync).

**Dry run is on by default.** Every feature then only logs what it would
change. A dry run is quick: subtitles are listed, not analysed. Turn it off once
the log looks right.

## Settings

The settings page has one section per topic, top to bottom:

| Section | What's in it |
|---|---|
| **Schedule** | Daily run times, run on start, dry run, maximum run time |
| **Library** | Media paths, file extensions, exclude patterns, fuzzy matching, untagged language |
| **File renaming** | On/off |
| **Subtitle sync** | On/off, offsets, backups, retries, timeout, extra ffsubsync arguments |
| **Image subtitle removal** | On/off, where saved tracks go |
| **Advanced** | Log level |

Each setting has a description on the settings page.

## Schedule

- **Daily run times**: local times such as `03:30`; add several for more runs.
  Times use Home Assistant's time zone. Leave the list empty to run only when
  the app starts.
- **Run when the app starts**: also runs right away on every start, so
  restarting the app is the way to run now.
- **Maximum run time**: stops starting new work after this long; the next run
  continues where this one stopped. Useful for the first, long run.

Bellyfin remembers what it has handled, so later runs only touch files that are
new or have changed. Stopping the app is always safe and quick: the subtitle
or MKV being worked on is left unchanged, and the next run starts it again.

## Skipping folders

As in Jellyfin, a folder containing a file named `.ignore` is skipped with all
of its subfolders. Folders starting with a dot are skipped too. For finer
control use **Exclude patterns**.

## File renaming

| Before | After |
|---|---|
| `video file [2010]dvdrip.avi` | `video file (2010).avi` |
| `video file[2010][Subs][English].srt` | `video file (2010).srt` |
| `Spirited Away [2001][Jpn][Forced].srt` | `Spirited Away (2001).ja.forced.srt` |
| `Heat.1995.Directors.Cut.DVDRip.XviD.mkv` | `Heat (1995) - Director's Cut.mkv` |
| `video file [2010]dvdrip-poster.jpg`, `.nfo`, trickplay folder | follow the video |

- Subtitles in the **untagged language** (default `en`) get no language tag;
  other languages get their ISO 639-1 code, which Jellyfin recognises.
- Episode files (`S01E02`) keep their video name; only their subtitles are tidied.
- If any new name in a video's group is taken, nothing in that group is renamed
  and a warning is logged.
- Every rename goes into `undo-renames.sh` in the app's config folder
  (`/addon_configs/local_bellyfin/` over Samba or SSH). Run it with `sh` to
  restore the old names.
- Jellyfin tracks items by path, so a renamed video can lose its watched state
  and manual metadata edits.

## Image subtitle removal

Blu-ray rips often carry image-based subtitles (PGS). Clients that can't show
them, such as the Jellyfin iPad app, make Jellyfin burn them into the picture,
which means transcoding the whole video. On a Raspberry Pi without hardware
transcoding that runs slower than real time.

For each MKV with PGS, VobSub or DVB subtitle tracks, Bellyfin:

1. **Saves** each track to a file: PGS as `.sup`, VobSub as `.idx` + `.sub`,
   named like other subtitles (`Title (Year).sup`, `Title (Year).ja.forced.sup`).
   A taken name gets `.track<N>` added; existing files are never overwritten.
2. **Keeps** any track it can't save, with a warning. DVB subtitles can't be
   saved by MKVToolNix, so they always stay.
3. **Remuxes** the MKV without the saved tracks into a hidden temp file next to
   it. Nothing is re-encoded; video, audio, text subtitles, chapters,
   attachments and track settings are copied as they are.
4. **Checks** the new file: same tracks in the same order (minus the removed
   ones) with the same codecs, languages, flags and names; duration within 1 s;
   same chapters and attachments; and the same track count seen by ffprobe.
5. **Replaces** the original only if every check passes. No backup of the MKV
   is kept; the saved tracks are the way back.

Files are skipped with a warning when there isn't enough free space (file size
plus 1 GiB or 5%), when the MKV is hard-linked (replacing it would break the
link and use the space twice), or when MKVToolNix can't see every track that
ffprobe sees (a remux could silently drop it).

**Where saved tracks go** (setting *Where to save the tracks*):

| Option | Location | Jellyfin |
|---|---|---|
| `archive` (default) | `<media path>/.bellyfin-subs/<same folders>/` | Ignored: the folder starts with a dot and contains an empty `.ignore` file |
| `next_to_video` | Beside the video | Offered as subtitles again, so choosing one still causes a transcode |

The replaced MKV gets a new modification time, so Jellyfin re-reads its track
list at the next library scan. Remuxing reads and writes the whole file, so the
first run over a large library can take many hours; use **Maximum run time** to
spread it over several nights.

## Subtitle sync

- Subtitles are only rewritten when the offset is at least **Minimum offset**,
  or the framerate needs correcting.
- With **Keep backups** on, the original is saved as `<name>.srt.orig` first.
- If ffsubsync's alignment looks unreliable, the file is left unchanged.
- ffsubsync runs at the lowest CPU and disk priority. Each app runs in its own
  container, so that mostly ranks work inside Bellyfin, not against Jellyfin;
  schedule runs for quiet hours.

## Logs

The **Log** tab shows the output since the app last started. Each run ends with
a summary that lists only counts above zero, for example:

```
Finished in 27.8 min
  614 files renamed
    2 MKV files stripped of image subtitles
    5 image subtitle tracks saved and removed
    6 subtitles shifted
    9 subtitles in sync, unchanged
```

Every run also adds one line to `run-history.log` in the app's config folder,
next to `undo-renames.sh`. It survives restarts and keeps the last 1000 runs.

## Tips

- Point **Media paths** at one folder for the first dry run to get a short log.
- Progress is stored in the app's own data folder. Uninstalling the app clears
  it; the next run then checks everything again and leaves finished files alone.
