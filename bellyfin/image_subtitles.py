"""Image subtitle removal: takes image-based subtitle tracks (PGS, VobSub, DVB)
out of MKV files, after saving each one to a file.

Clients that can't render image subtitles make Jellyfin burn them into the
picture, which forces a full video transcode. The feature (ImageSubtitles)
decides which MKVs to look at and keeps their results in the state file; the
engine below saves each track first, then remuxes the MKV without the tracks
that were saved, checks the result, and only then replaces the original.
Nothing is re-encoded.

Tools: mkvmerge -J (inspect), mkvextract (save), mkvmerge (remux), and ffprobe
as an independent track count, because mkvmerge silently leaves out tracks it
can't read, and a remux would then drop them without any trace.
"""

from __future__ import annotations

import filecmp
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple

import tools
from library import Folder, rel, remove_leftovers
from naming import LANGUAGE_ALIASES, subtitle_name
from state import fingerprint, save_state
from summary import SummaryRow

if TYPE_CHECKING:
    from bellyfin import Run

log = logging.getLogger("bellyfin")

MKVMERGE = os.environ.get("BELLYFIN_MKVMERGE", "mkvmerge")
MKVEXTRACT = os.environ.get("BELLYFIN_MKVEXTRACT", "mkvextract")
FFPROBE = os.environ.get("BELLYFIN_FFPROBE", "ffprobe")


class ImageCodec(NamedTuple):
    label: str  # for log lines
    ext: str | None  # extension of the saved file; None: mkvextract can't save it


IMAGE_CODECS = {
    "S_HDMV/PGS": ImageCodec("PGS", "sup"),
    "S_VOBSUB": ImageCodec("VobSub", "idx"),
    "S_DVBSUB": ImageCodec("DVB", None),
}
ARCHIVE_DIR = ".bellyfin-subs"
TMP_MKV_SUFFIX = ".bellyfin-tmp.mkv"
EXTRACT_DIR_PREFIX = ".bellyfin-extract-"
GIB = 1024**3
DURATION_TOLERANCE_NS = 1_000_000_000
# Track properties that must survive the remux unchanged.
KEPT_PROPERTIES = (
    "codec_id",
    "language",
    "language_ietf",
    "track_name",
    "default_track",
    "forced_track",
    "enabled_track",
    "flag_hearing_impaired",
    "flag_visual_impaired",
    "flag_original",
    "flag_commentary",
    "pixel_dimensions",
    "display_dimensions",
    "audio_channels",
    "audio_sampling_frequency",
)


class StripError(Exception):
    """Something went wrong; the original file is untouched."""


@dataclass
class Track:
    id: int
    codec_id: str
    language: str | None  # ISO 639-1 where known, None for und
    forced: bool
    hearing_impaired: bool
    name: str

    def describe(self) -> str:
        extra = "".join(
            [
                ", forced" if self.forced else "",
                ", SDH" if self.hearing_impaired else "",
                f", “{self.name}”" if self.name else "",
            ]
        )
        label = IMAGE_CODECS[self.codec_id].label
        return f"track {self.id} {label} {self.language or 'und'}{extra}"


@dataclass
class Plan:
    """What would happen to one MKV."""

    mkv: Path
    info: dict[str, Any]
    tracks: list[Track]  # all image tracks
    # track id -> file names to try, in order (.sup, or .idx for a VobSub pair)
    candidates: dict[int, list[Path]] = field(default_factory=dict)
    saved: dict[int, Path] = field(default_factory=dict)  # filled by extract()
    unextractable: list[Track] = field(default_factory=list)

    @property
    def to_remove(self) -> list[Track]:
        return [t for t in self.tracks if t.id in self.saved]

    @property
    def kept(self) -> list[Track]:
        return [t for t in self.tracks if t.id not in self.saved]

    def preview(self, track_id: int) -> Path:
        """The name extract() will most likely use, for dry-run logs."""
        names = self.candidates[track_id]
        return next((c for c in names if not c.exists()), names[0])


@dataclass
class Result:
    status: str  # stripped | kept | skipped
    saved: int = 0
    kept: int = 0
    detail: str = ""


# Remuxing a large Blu-ray episode over USB on a Pi can take a while.
STRIP_TIMEOUT_SECONDS = 4 * 3600
# MKV results that aren't retried while the file is unchanged.
STRIP_DONE = frozenset({"clean", "stripped", "kept", "unreadable"})


class ImageSubtitles:
    """The image subtitle removal feature."""

    name: str = "Image subtitle removal"
    option: str = "strip_image_subtitles"
    failure_key: str = "strip_failed"
    summary_rows: Sequence[SummaryRow] = (
        SummaryRow("stripped", "MKV files stripped of image subtitles"),
        SummaryRow("strip_planned", "MKV files would be stripped of image subtitles"),
        SummaryRow("tracks_saved", "image subtitle tracks saved and removed"),
        SummaryRow(
            "tracks_planned", "image subtitle tracks would be saved and removed"
        ),
        SummaryRow(
            "tracks_kept",
            "image subtitle tracks kept (can't be saved, see warnings)",
            dry_label="image subtitle tracks would be kept (can't be saved)",
        ),
        SummaryRow("strip_skipped", "MKV files skipped (see warnings)"),
        SummaryRow("strip_failed", "MKV files left unchanged after an error"),
    )

    def required_tools(self, options: dict[str, Any]) -> list[tuple[str, str]]:
        return [(MKVMERGE, ""), (MKVEXTRACT, ""), (FFPROBE, "")]

    def history_parts(self, counts: dict[str, int], dry: bool) -> list[str]:
        if dry:
            return [f"{counts['strip_planned']} MKVs would be stripped"]
        return [f"{counts['stripped']} MKVs stripped"]

    def process(self, run: Run, folder: Folder) -> Folder:
        """Remove image subtitle tracks from the MKVs in one folder."""
        if not run.dry:
            remove_leftovers(folder, TMP_MKV_SUFFIX)
        for video in sorted(folder.videos.values()):
            if not video.lower().endswith(".mkv"):
                continue
            if run.out_of_time():
                break
            mkv = folder.path / video
            if not run.excluded(mkv):
                with run.guard(mkv, folder.root, "strip_failed"):
                    self.strip_mkv(run, mkv, folder.root)
        return folder

    def strip_mkv(self, run: Run, mkv: Path, root: Path) -> None:
        record = run.state["mkv"].get(str(mkv))
        if (
            record
            and record.get("fingerprint") == fingerprint(mkv)
            and record.get("status") in STRIP_DONE
        ):
            return
        location = run.options["image_subtitle_location"]
        try:
            plan = plan_for(mkv, root, location, run.options["untagged_language"])
        except (StripError, subprocess.TimeoutExpired) as exc:
            log.error("Could not inspect %s: %s", rel(mkv, root), exc)
            run.counts["strip_failed"] += 1
            return
        if plan is None:
            self.remember(run, mkv, "clean")
            return
        if run.dry:
            self.log_plan(run, plan, root)
            return

        if not plan.candidates:
            for track in plan.unextractable:
                log.warning(
                    "Keeping %s in %s: mkvextract can't save this format",
                    track.describe(),
                    rel(mkv, root),
                )
            run.counts["tracks_kept"] += len(plan.tracks)
            self.remember(run, mkv, "kept", kept=len(plan.tracks))
            return
        if mkv.stat().st_nlink > 1:
            log.warning(
                "Skipping %s: it is hard-linked; replacing it would break the link "
                "and use the space twice",
                rel(mkv, root),
            )
            run.counts["strip_skipped"] += 1
            return
        enough, detail = free_space_ok(mkv)
        if not enough:
            log.warning(
                "Skipping %s: not enough free space (%s)", rel(mkv, root), detail
            )
            run.counts["strip_skipped"] += 1
            return

        log.info("Removing image subtitles from %s", rel(mkv, root))
        if location == "archive":
            ensure_archive_marker(root)
        t0 = time.monotonic()
        try:
            result = apply(plan, STRIP_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            log.error(
                "  left unchanged: timed out after %d min", STRIP_TIMEOUT_SECONDS // 60
            )
            run.counts["strip_failed"] += 1
            return
        except (StripError, OSError) as exc:
            log.error("  left unchanged: %s", exc)
            run.counts["strip_failed"] += 1
            return
        if result.status == "skipped":
            log.warning("  left unchanged: %s", result.detail)
            run.counts["strip_skipped"] += 1
            self.remember(run, mkv, "unreadable", detail=result.detail)
        elif result.status == "kept":
            run.counts["tracks_kept"] += result.kept
            self.remember(run, mkv, "kept", kept=result.kept)
        else:
            log.info(
                "  done: %d track(s) removed%s (took %.0f s)",
                result.saved,
                f", {result.kept} kept" if result.kept else "",
                time.monotonic() - t0,
            )
            run.counts["stripped"] += 1
            run.counts["tracks_saved"] += result.saved
            run.counts["tracks_kept"] += result.kept
            self.remember(
                run,
                mkv,
                "stripped" if not result.kept else "kept",
                saved=result.saved,
                kept=result.kept,
            )

    def log_plan(self, run: Run, plan: Plan, root: Path) -> None:
        log.info("Would remove image subtitles from %s:", rel(plan.mkv, root))
        for track in plan.tracks:
            if track.id in plan.candidates:
                log.info("  %s → %s", track.describe(), shown(plan.preview(track.id)))
                run.counts["tracks_planned"] += 1
            else:
                log.info("  %s: would be kept (can't be saved)", track.describe())
                run.counts["tracks_kept"] += 1
        if plan.candidates:
            run.counts["strip_planned"] += 1

    def remember(self, run: Run, mkv: Path, status: str, **extra: Any) -> None:
        """Record an MKV's result, so it isn't looked at again while unchanged."""
        if run.dry:
            return
        run.state["mkv"][str(mkv)] = {
            "status": status,
            "fingerprint": fingerprint(mkv),
            **extra,
            "updated": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        save_state(run.state, run.state_path)


# --------------------------------------------------------------------------- inspection


def identify(path: Path) -> dict[str, Any]:
    proc = tools.run([MKVMERGE, "-J", str(path)], timeout=300)
    if proc.returncode not in (0, 1):
        raise StripError(
            f"mkvmerge -J failed: {proc.stderr.strip() or proc.stdout.strip()}"
        )
    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise StripError(f"mkvmerge -J returned no JSON: {exc}") from exc
    container = info.get("container", {})
    if not container.get("recognized") or not container.get("supported"):
        raise StripError("mkvmerge can't read this file")
    return info


def ffprobe_counts(path: Path) -> tuple[int, int]:
    """(tracks, attachments) as ffprobe sees them. ffprobe shows attached cover
    images as video streams, so those count as attachments here."""
    proc = tools.run(
        [
            FFPROBE,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type:stream_disposition=attached_pic",
            "-of",
            "json",
            str(path),
        ],
        timeout=300,
    )
    if proc.returncode != 0:
        raise StripError(f"ffprobe failed: {proc.stderr.strip()}")
    try:
        streams = json.loads(proc.stdout or "{}").get("streams", [])
    except json.JSONDecodeError as exc:
        raise StripError(f"ffprobe returned no JSON: {exc}") from exc
    attachments = sum(
        1
        for st in streams
        if st.get("codec_type") == "attachment"
        or st.get("disposition", {}).get("attached_pic") == 1
    )
    return len(streams) - attachments, attachments


def language_code(props: dict[str, Any]) -> str | None:
    """ISO 639-1 code from a track's language fields, None for und/unknown."""
    for raw in (props.get("language_ietf"), props.get("language")):
        if not raw:
            continue
        primary = raw.split("-")[0].lower()
        if primary in ("und", "zxx", "mis", "mul"):
            return None
        return LANGUAGE_ALIASES.get(primary, primary)
    return None


def image_tracks(info: dict[str, Any]) -> list[Track]:
    out = []
    for t in info.get("tracks", []):
        props = t.get("properties", {})
        codec = props.get("codec_id", "")
        if t.get("type") == "subtitles" and codec in IMAGE_CODECS:
            out.append(
                Track(
                    id=t["id"],
                    codec_id=codec,
                    language=language_code(props),
                    forced=bool(props.get("forced_track")),
                    hearing_impaired=bool(props.get("flag_hearing_impaired")),
                    name=props.get("track_name") or "",
                )
            )
    return out


# --------------------------------------------------------------------------- naming


def archive_dir(mkv: Path, root: Path, location: str) -> Path:
    if location == "next_to_video":
        return mkv.parent
    return root / ARCHIVE_DIR / mkv.parent.relative_to(root)


def plan_names(plan: Plan, dest_dir: Path, untagged_language: str) -> None:
    """Candidate file names per track: Title (Year)[.lang][.forced][.sdh].sup first,
    then the same with ".track<id>" added.

    The final choice happens when the file is placed: a name whose file already
    exists is used only if the content is identical (an earlier interrupted run);
    otherwise the next candidate is tried. Existing files are never overwritten.
    """
    stem = plan.mkv.stem
    claimed: set[str] = set()
    for track in plan.tracks:
        ext = IMAGE_CODECS[track.codec_id].ext
        if ext is None:
            plan.unextractable.append(track)
            continue
        flags = (["forced"] if track.forced else []) + (
            ["sdh"] if track.hearing_impaired else []
        )
        base = subtitle_name(stem, track.language, flags, ext, untagged_language)[
            : -len(ext) - 1
        ]
        # Never empty: track ids are unique, so no other track claims ".track<id>".
        bases = [
            c
            for c in (base, f"{base}.track{track.id}")
            if not any(n in claimed for n in _file_names(c, ext))
        ]
        claimed.update(_file_names(bases[0], ext))
        plan.candidates[track.id] = [dest_dir / f"{c}.{ext}" for c in bases]


def _file_names(base: str, ext: str) -> list[str]:
    return [f"{base}.idx", f"{base}.sub"] if ext == "idx" else [f"{base}.{ext}"]


# --------------------------------------------------------------------------- extraction


def extract(plan: Plan, timeout: int) -> dict[int, str]:
    """Save planned tracks into plan.saved; returns {track id: error} for failures.

    Extracts into a hidden temp folder inside the destination folder (same file
    system), then moves files into place without ever overwriting.
    """
    if not plan.candidates:
        return {}
    dest_dir = next(iter(plan.candidates.values()))[0].parent
    dest_dir.mkdir(parents=True, exist_ok=True)
    for stale in dest_dir.glob(EXTRACT_DIR_PREFIX + "*"):  # left by a killed run
        shutil.rmtree(stale, ignore_errors=True)
    failures: dict[int, str] = {}
    with tempfile.TemporaryDirectory(prefix=EXTRACT_DIR_PREFIX, dir=dest_dir) as tmp:
        tmpdir = Path(tmp)

        def out(track_id: int) -> Path:
            # VobSub: mkvextract writes <name>.idx and <name>.sub when given <name>.sub
            return (
                tmpdir / f"{track_id}.{'sub' if _is_vobsub(plan, track_id) else 'sup'}"
            )

        ids = list(plan.candidates)
        # One pass over the file for all tracks; one call per track only if the
        # combined call fails, to find out which track is the problem.
        proc = tools.run(
            [MKVEXTRACT, str(plan.mkv), "tracks"] + [f"{i}:{out(i)}" for i in ids],
            timeout=timeout,
        )
        if proc.returncode not in (0, 1):
            for i in ids:
                one = tools.run(
                    [MKVEXTRACT, str(plan.mkv), "tracks", f"{i}:{out(i)}"],
                    timeout=timeout,
                )
                if one.returncode not in (0, 1):
                    failures[i] = _last_line(one) or "mkvextract failed"
        for i in ids:
            if i in failures:
                continue
            vobsub = _is_vobsub(plan, i)
            error = _check_extracted(out(i), vobsub)
            if error is None:
                for candidate in plan.candidates[i]:
                    error = _place(out(i), candidate, vobsub)
                    if error is None:
                        plan.saved[i] = candidate
                        break
            if error is not None:
                failures[i] = error
    return failures


def _is_vobsub(plan: Plan, track_id: int) -> bool:
    return plan.candidates[track_id][0].suffix == ".idx"


def _last_line(proc: subprocess.CompletedProcess[str]) -> str:
    lines = (proc.stderr or proc.stdout or "").strip().splitlines()
    return lines[-1] if lines else ""


def _pair(tmp: Path, vobsub: bool) -> list[Path]:
    """The extracted file(s) for one track: x.sup, or x.idx + x.sub."""
    return [tmp.with_suffix(".idx"), tmp.with_suffix(".sub")] if vobsub else [tmp]


def _check_extracted(tmp: Path, vobsub: bool) -> str | None:
    for f in _pair(tmp, vobsub):
        if not f.is_file() or f.stat().st_size == 0:
            return f"no output ({f.suffix} file missing or empty)"
    if not vobsub:
        with tmp.open("rb") as f:
            if f.read(2) != b"PG":
                return "output is not a PGS stream"
    return None


def _place(tmp: Path, target: Path, vobsub: bool) -> str | None:
    """Move tmp file(s) to target name(s). Returns an error if the name is taken
    by a different file; an identical existing file counts as success."""
    sources = _pair(tmp, vobsub)
    dests = [target.with_suffix(src.suffix) for src in sources]
    for src, dst in zip(sources, dests, strict=True):
        if dst.exists() and not filecmp.cmp(src, dst, shallow=False):
            return f"{dst.name} already exists with different content"
    placed: list[Path] = []
    for src, dst in zip(sources, dests, strict=True):
        if dst.exists():
            continue  # identical, saved by an earlier interrupted run
        try:
            os.link(src, dst)  # fails if dst exists: never overwrites
        except FileExistsError:
            error: str | None = f"{dst.name} appeared in the meantime"
        except OSError:  # file systems without hard links
            error = _copy_new(src, dst)
        else:
            error = None
        if error is not None:
            _rollback(placed)
            return error
        placed.append(dst)
    return None


def _copy_new(src: Path, dst: Path) -> str | None:
    """Copy src to dst, which must not exist yet; returns an error or None."""
    try:
        f_out = dst.open("xb")
    except FileExistsError:
        return f"{dst.name} appeared in the meantime"
    except OSError as exc:
        return f"could not write {dst.name}: {exc}"
    try:
        with f_out, src.open("rb") as f_in:
            shutil.copyfileobj(f_in, f_out)
    except OSError as exc:
        _rollback([dst])  # ours, and only partly written
        return f"could not write {dst.name}: {exc}"
    return None


def _rollback(paths: list[Path]) -> None:
    for p in paths:
        with suppress(OSError):
            p.unlink()


# --------------------------------------------------------------------------- remux + verify


def temp_path(mkv: Path) -> Path:
    return mkv.with_name("." + mkv.stem + TMP_MKV_SUFFIX)


def remux(mkv: Path, remove_ids: list[int], timeout: int) -> Path:
    tmp = temp_path(mkv)
    tmp.unlink(missing_ok=True)
    ids = ",".join(str(i) for i in remove_ids)
    try:
        proc = tools.run(
            [MKVMERGE, "-q", "-o", str(tmp), "--subtitle-tracks", f"!{ids}", str(mkv)],
            timeout=timeout,
        )
    except BaseException:
        _rollback([tmp])
        raise
    if proc.returncode not in (0, 1):  # 1 = warnings, file still written
        _rollback([tmp])
        raise StripError(
            f"mkvmerge failed: {(proc.stderr or proc.stdout).strip()[-300:]}"
        )
    if proc.returncode == 1:
        log.warning(
            "  mkvmerge warnings: %s", (proc.stdout or proc.stderr).strip()[-300:]
        )
    return tmp


def verify(
    original: dict[str, Any],
    new: dict[str, Any],
    removed: list[int],
    kept_image_ids: list[int],
    new_ffprobe: tuple[int, int],
) -> str | None:
    """Return a reason if the remuxed file doesn't match expectations, else None."""
    expected = [t for t in original["tracks"] if t["id"] not in removed]
    got = new.get("tracks", [])
    if len(got) != len(expected):
        return f"expected {len(expected)} tracks, found {len(got)}"
    for want, have in zip(expected, got, strict=True):
        if want["type"] != have["type"]:
            return f"track order changed ({want['type']} became {have['type']})"
        for key in KEPT_PROPERTIES:
            a, b = want["properties"].get(key), have["properties"].get(key)
            if a != b:
                return f"track {have['id']} {key} changed ({a!r} → {b!r})"
    left = [
        t
        for t in got
        if t["type"] == "subtitles" and t["properties"].get("codec_id") in IMAGE_CODECS
    ]
    if len(left) != len(kept_image_ids):
        return f"{len(left)} image subtitle tracks left, expected {len(kept_image_ids)}"
    d_old = original["container"]["properties"].get("duration")
    d_new = new["container"]["properties"].get("duration")
    if d_old and (not d_new or abs(d_old - d_new) > DURATION_TOLERANCE_NS):
        return f"duration changed ({_secs(d_old)} → {_secs(d_new)})"
    if _chapters(original) != _chapters(new):
        return f"chapters changed ({_chapters(original)} → {_chapters(new)})"
    if len(original.get("attachments", [])) != len(new.get("attachments", [])):
        return "number of attachments changed"
    if new_ffprobe != (len(expected), len(original.get("attachments", []))):
        return f"ffprobe sees {new_ffprobe[0]} tracks/{new_ffprobe[1]} attachments"
    return None


def _chapters(info: dict[str, Any]) -> int:
    return sum(c.get("num_entries", 0) for c in info.get("chapters", []))


def _secs(ns: int | None) -> str:
    return "?" if not ns else f"{ns / 1e9:.1f} s"


def swap(tmp: Path, mkv: Path) -> None:
    """Replace mkv with tmp in one step. The new file gets a new modification
    time on purpose, so Jellyfin re-reads its track list on the next scan."""
    with tmp.open("rb") as f:
        os.fsync(f.fileno())
    with suppress(OSError):
        shutil.copymode(mkv, tmp)
    os.replace(tmp, mkv)


# --------------------------------------------------------------------------- one file


def plan_for(
    mkv: Path, root: Path, location: str, untagged_language: str
) -> Plan | None:
    """Plan for one MKV, or None if it has no image subtitle tracks."""
    info = identify(mkv)
    tracks = image_tracks(info)
    if not tracks:
        return None
    plan = Plan(mkv, info, tracks)
    plan_names(plan, archive_dir(mkv, root, location), untagged_language)
    return plan


def free_space_ok(mkv: Path) -> tuple[bool, str]:
    size = mkv.stat().st_size
    need = size + max(GIB, size // 20)
    free = shutil.disk_usage(mkv.parent).free
    return (
        free >= need,
        f"needs {need / GIB:.1f} GiB free, {free / GIB:.1f} GiB available",
    )


def ensure_archive_marker(root: Path) -> None:
    """Jellyfin skips folders with an (empty!) .ignore file and dot-folders."""
    marker = root / ARCHIVE_DIR / ".ignore"
    if not marker.exists():
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()


def apply(plan: Plan, timeout: int) -> Result:
    """Save, remux, verify, swap. Any failure, or a stop request, leaves the
    original untouched."""
    mkv = plan.mkv
    for t in plan.unextractable:
        log.warning("  keeping %s: mkvextract can't save this format", t.describe())

    tracks_seen, attachments_seen = ffprobe_counts(mkv)
    if (tracks_seen, attachments_seen) != (
        len(plan.info["tracks"]),
        len(plan.info.get("attachments", [])),
    ):
        return Result(
            "skipped",
            kept=len(plan.tracks),
            detail=(
                f"mkvmerge sees {len(plan.info['tracks'])} tracks but ffprobe sees "
                f"{tracks_seen}; a remux could lose tracks"
            ),
        )

    failures = extract(plan, timeout)
    for track in plan.tracks:
        if track.id in failures:
            log.warning(
                "  keeping %s: could not save it (%s)",
                track.describe(),
                failures[track.id],
            )
    removed = plan.to_remove
    for track in removed:
        log.info("  saved %s → %s", track.describe(), shown(plan.saved[track.id]))
    if not removed:
        return Result("kept", kept=len(plan.tracks), detail="no track could be saved")

    tmp = remux(mkv, [t.id for t in removed], timeout)
    try:
        new_info = identify(tmp)
        reason = verify(
            plan.info,
            new_info,
            [t.id for t in removed],
            [t.id for t in plan.kept],
            ffprobe_counts(tmp),
        )
        if reason:
            raise StripError(f"remuxed file failed checks: {reason}")
        if tools.STOP.is_set():
            raise tools.Stopped
        swap(tmp, mkv)
    except BaseException:
        _rollback([tmp])
        raise
    return Result("stripped", saved=len(removed), kept=len(plan.kept))


def shown(target: Path) -> str:
    """'.bellyfin-subs/Show/S01/x.sup' style path for logs, or just the name."""
    parts = target.parts
    if ARCHIVE_DIR in parts:
        return str(Path(*parts[parts.index(ARCHIVE_DIR) :]))
    return target.name
