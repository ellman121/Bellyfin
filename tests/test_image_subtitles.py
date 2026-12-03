"""Tests for image subtitle removal (image_subtitles.py).

Pure-logic tests always run. Tests marked "real" build tiny MKV files and use
the real mkvmerge/mkvextract/ffprobe/ffmpeg; they're skipped if those are missing.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

import logging
import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bellyfin"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import image_subtitles
import library  # after sys.path setup
import tools
from fixtures import (
    LibraryCase,
    make_dvb_mkv,
    make_mkv,
    tools_available,
    tracks,
)

real = unittest.skipUnless(tools_available(), "needs ffmpeg and MKVToolNix")


def info_with(*subs, duration=5_000_000_000, chapters=0, attachments=0):
    """A minimal mkvmerge -J result: video, audio, then the given subtitle tracks."""
    t = [
        {"id": 0, "type": "video", "properties": {"codec_id": "V_MPEG4/ISO/AVC"}},
        {
            "id": 1,
            "type": "audio",
            "properties": {"codec_id": "A_AAC", "language": "jpn"},
        },
    ]
    for i, (codec, props) in enumerate(subs, start=2):
        t.append(
            {"id": i, "type": "subtitles", "properties": {"codec_id": codec, **props}}
        )
    return {
        "container": {
            "recognized": True,
            "supported": True,
            "properties": {"duration": duration},
        },
        "tracks": t,
        "chapters": [{"num_entries": chapters}] if chapters else [],
        "attachments": [{}] * attachments,
    }


class LogicTest(unittest.TestCase):
    def test_language_codes(self):
        self.assertEqual(
            image_subtitles.language_code({"language": "jpn", "language_ietf": "ja"}),
            "ja",
        )
        self.assertEqual(image_subtitles.language_code({"language": "ger"}), "de")
        self.assertEqual(
            image_subtitles.language_code({"language_ietf": "zh-Hans"}), "zh"
        )
        self.assertIsNone(
            image_subtitles.language_code({"language": "und", "language_ietf": "und"})
        )
        self.assertIsNone(image_subtitles.language_code({}))

    def test_names_flags_clashes_and_unextractable(self):
        info = info_with(
            ("S_HDMV/PGS", {"language": "eng"}),
            ("S_HDMV/PGS", {"language": "jpn", "forced_track": True}),
            ("S_VOBSUB", {"language": "ger", "flag_hearing_impaired": True}),
            ("S_DVBSUB", {"language": "fre"}),
            ("S_TEXT/UTF8", {"language": "eng"}),
            ("S_HDMV/PGS", {"language": "und"}),
        )
        plan = image_subtitles.Plan(
            Path("/m/Film (2010).mkv"), info, image_subtitles.image_tracks(info)
        )
        image_subtitles.plan_names(plan, Path("/m/arch"), "en")
        names = {i: [p.name for p in c] for i, c in plan.candidates.items()}
        self.assertEqual(names[2], ["Film (2010).sup", "Film (2010).track2.sup"])
        self.assertEqual(names[3][0], "Film (2010).ja.forced.sup")
        self.assertEqual(names[4][0], "Film (2010).de.sdh.idx")
        self.assertEqual(
            names[7], ["Film (2010).track7.sup"]
        )  # und = untagged, base taken
        self.assertEqual([t.id for t in plan.unextractable], [5])  # DVB
        self.assertNotIn(6, names)  # text subtitles are never touched

    def test_verify(self):
        orig = info_with(
            ("S_HDMV/PGS", {"language": "eng"}),
            ("S_TEXT/UTF8", {"language": "eng", "default_track": True}),
            chapters=4,
        )
        good = info_with(
            ("S_TEXT/UTF8", {"language": "eng", "default_track": True}), chapters=4
        )
        ok = image_subtitles.verify(orig, good, [2], [], (3, 0))
        self.assertIsNone(ok)
        flag_lost = info_with(("S_TEXT/UTF8", {"language": "eng"}), chapters=4)
        self.assertIn(
            "default_track",
            image_subtitles.verify(orig, flag_lost, [2], [], (3, 0)) or "",
        )
        short = info_with(
            ("S_TEXT/UTF8", {"language": "eng", "default_track": True}),
            chapters=4,
            duration=3_000_000_000,
        )
        self.assertIn(
            "duration", image_subtitles.verify(orig, short, [2], [], (3, 0)) or ""
        )
        no_chapters = info_with(
            ("S_TEXT/UTF8", {"language": "eng", "default_track": True})
        )
        self.assertIn(
            "chapters", image_subtitles.verify(orig, no_chapters, [2], [], (3, 0)) or ""
        )
        self.assertIn(
            "ffprobe", image_subtitles.verify(orig, good, [2], [], (2, 0)) or ""
        )
        missing = info_with(chapters=4)
        self.assertIn(
            "expected 3 tracks",
            image_subtitles.verify(orig, missing, [2], [], (2, 0)) or "",
        )


class Base(LibraryCase):
    def setUp(self):
        super().setUp()
        self.work = self.base / "work"
        self.options.update(
            strip_image_subtitles=True, sync_subtitles=False, rename_files=False
        )

    def episode(self, rel="Show/Season 1/Show S01E01.mkv", subs=None):
        subs = (
            subs
            if subs is not None
            else [
                {"kind": "pgs", "language": "eng", "default": True},
                {"kind": "pgs", "language": "jpn", "forced": True, "name": "Signs"},
                {"kind": "vobsub", "language": "ger"},
                {"kind": "srt", "language": "eng"},
            ]
        )
        path = self.media / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        return make_mkv(path, self.work / path.stem, subs)

    def archive(self, rel="Show/Season 1"):
        return self.media / image_subtitles.ARCHIVE_DIR / rel

    def codecs(self, mkv):
        return [t["properties"]["codec_id"] for t in tracks(mkv)]


@real
class StripRunTest(Base):
    def test_dry_run_lists_without_changes(self):
        mkv = self.episode()
        before = mkv.stat()
        with self.assertLogs("bellyfin", level="INFO") as logs:
            counts = self.run_once(dry_run=True)
        self.assertEqual((counts["strip_planned"], counts["tracks_planned"]), (1, 3))
        self.assertEqual(mkv.stat().st_mtime_ns, before.st_mtime_ns)
        self.assertFalse((self.media / image_subtitles.ARCHIVE_DIR).exists())
        self.assertIn("Show S01E01.ja.forced.sup", "\n".join(logs.output))

    def test_strip_archive_and_second_run(self):
        mkv = self.episode()
        counts = self.run_once()
        self.assertEqual((counts["stripped"], counts["tracks_saved"]), (1, 3))
        self.assertEqual(self.codecs(mkv), ["V_MPEG4/ISO/AVC", "A_AAC", "S_TEXT/UTF8"])
        arch = self.archive()
        self.assertEqual(
            sorted(p.name for p in arch.iterdir()),
            [
                "Show S01E01.de.idx",
                "Show S01E01.de.sub",
                "Show S01E01.ja.forced.sup",
                "Show S01E01.sup",
            ],
        )
        marker = self.media / image_subtitles.ARCHIVE_DIR / ".ignore"
        self.assertTrue(marker.is_file())
        self.assertEqual(
            marker.stat().st_size, 0
        )  # non-empty would be read as patterns
        self.assertEqual((arch / "Show S01E01.sup").read_bytes()[:2], b"PG")
        # second run: state says done, nothing inspected or changed
        mtime = mkv.stat().st_mtime_ns
        with mock.patch.object(
            image_subtitles, "identify", side_effect=AssertionError("inspected")
        ):
            counts = self.run_once()
        self.assertEqual(counts["stripped"], 0)
        self.assertEqual(mkv.stat().st_mtime_ns, mtime)

    def test_next_to_video_after_rename(self):
        self.episode(
            "Film/Film [2010] dvdrip.mkv",
            [{"kind": "pgs", "language": "eng"}, {"kind": "pgs", "language": "jpn"}],
        )
        self.run_once(rename_files=True, image_subtitle_location="next_to_video")
        self.assertEqual(
            sorted(p.name for p in (self.media / "Film").iterdir()),
            ["Film (2010).ja.sup", "Film (2010).mkv", "Film (2010).sup"],
        )

    def test_archive_ignored_by_rename_and_sync(self):
        self.episode()
        self.run_once()
        stray = self.archive() / "Messy [2010] dvdrip.mkv"
        stray.write_bytes(b"")
        (self.archive() / "Messy [2010] dvdrip.srt").write_text("1\n")
        found = list(library.walk(self.media, ["mkv"], ["srt"]))
        self.assertTrue(
            all(image_subtitles.ARCHIVE_DIR not in f.path.parts for f in found)
        )
        self.run_once(rename_files=True, sync_subtitles=True)
        self.assertTrue(stray.exists())

    def test_existing_files_never_overwritten(self):
        mkv = self.episode(subs=[{"kind": "pgs", "language": "eng"}])
        arch = self.archive()
        arch.mkdir(parents=True)
        (arch / "Show S01E01.sup").write_bytes(b"someone else's file")
        self.run_once()
        self.assertEqual(
            (arch / "Show S01E01.sup").read_bytes(), b"someone else's file"
        )
        self.assertEqual((arch / "Show S01E01.track2.sup").read_bytes()[:2], b"PG")
        self.assertEqual(self.codecs(mkv), ["V_MPEG4/ISO/AVC", "A_AAC"])

    def test_identical_file_from_interrupted_run_is_reused(self):
        mkv = self.episode(subs=[{"kind": "pgs", "language": "eng"}])
        info = image_subtitles.identify(mkv)
        plan = image_subtitles.Plan(mkv, info, image_subtitles.image_tracks(info))
        image_subtitles.plan_names(plan, self.archive(), "en")
        image_subtitles.extract(plan, 60)  # saved, then "crashed" before the remux
        self.run_once()
        self.assertEqual(
            sorted(p.name for p in self.archive().iterdir()), ["Show S01E01.sup"]
        )
        self.assertEqual(self.codecs(mkv), ["V_MPEG4/ISO/AVC", "A_AAC"])

    def test_failed_check_leaves_original(self):
        mkv = self.episode()
        before = mkv.read_bytes()
        with (
            mock.patch.object(
                image_subtitles, "verify", return_value="simulated mismatch"
            ),
            self.assertLogs("bellyfin", level="ERROR") as logs,
        ):
            counts = self.run_once()
        self.assertEqual(counts["strip_failed"], 1)
        self.assertEqual(mkv.read_bytes(), before)
        self.assertIn("simulated mismatch", "\n".join(logs.output))
        self.assertEqual(
            [p for p in mkv.parent.iterdir() if p.name.startswith(".")], []
        )
        # saved copies stay; the next run reuses them and finishes the job
        counts = self.run_once()
        self.assertEqual(counts["stripped"], 1)

    def test_track_mkvmerge_cannot_read_blocks_remux(self):
        mkv = make_dvb_mkv(self.media / "Rec" / "Recording.mkv", self.work / "dvb")
        mkv_with_pgs = self.episode("Rec2/Recording 2.mkv")
        before = mkv.read_bytes()
        # Recording.mkv has no image track mkvmerge can see, so it's "clean";
        # make sure a file whose counts disagree is never remuxed:
        with (
            mock.patch.object(image_subtitles, "ffprobe_counts", return_value=(99, 0)),
            self.assertLogs("bellyfin", level="WARNING"),
        ):
            counts = self.run_once()
        self.assertEqual(counts["strip_skipped"], 1)
        self.assertEqual(mkv.read_bytes(), before)
        self.assertIn("S_HDMV/PGS", self.codecs(mkv_with_pgs))
        self.assertEqual(
            image_subtitles.ffprobe_counts(mkv), (2, 0)
        )  # ffprobe does see the DVB track
        self.assertEqual(len(tracks(mkv)), 1)  # mkvmerge doesn't

    def test_hardlinked_and_low_space_skipped(self):
        mkv = self.episode()
        os.link(mkv, self.work / "link.mkv")
        with self.assertLogs("bellyfin", level="WARNING") as logs:
            counts = self.run_once()
        self.assertEqual(counts["strip_skipped"], 1)
        self.assertIn("hard-linked", "\n".join(logs.output))
        (self.work / "link.mkv").unlink()
        with (
            mock.patch.object(
                image_subtitles.shutil,
                "disk_usage",
                return_value=SimpleNamespace(free=10),
            ),
            self.assertLogs("bellyfin", level="WARNING") as logs,
        ):
            counts = self.run_once()
        self.assertEqual(counts["strip_skipped"], 1)
        self.assertIn("not enough free space", "\n".join(logs.output))
        self.assertIn("S_HDMV/PGS", self.codecs(mkv))

    def test_stop_before_swap_leaves_original(self):
        mkv = self.episode()
        before = mkv.read_bytes()
        self.addCleanup(tools.STOP.clear)

        def stop_during_checks(*_args):
            tools.STOP.set()  # as the signal handler would; the checks pass

        with mock.patch.object(
            image_subtitles, "verify", side_effect=stop_during_checks
        ):
            counts = self.run_once()
        self.assertEqual((counts["stripped"], counts["strip_failed"]), (0, 0))
        self.assertEqual(mkv.read_bytes(), before)
        self.assertFalse(image_subtitles.temp_path(mkv).exists())

    def test_leftovers_removed(self):
        mkv = self.episode(subs=[{"kind": "pgs", "language": "eng"}])
        leftover = image_subtitles.temp_path(mkv)
        leftover.write_bytes(b"half a remux")
        stale = self.archive() / (image_subtitles.EXTRACT_DIR_PREFIX + "killed")
        stale.mkdir(parents=True)
        self.run_once()
        self.assertFalse(leftover.exists())
        self.assertFalse(stale.exists())

    def test_other_formats_untouched(self):
        mp4 = self.media / "Clip" / "Clip.mp4"
        mp4.parent.mkdir()
        mp4.write_bytes(b"not inspected")
        with mock.patch.object(
            image_subtitles, "identify", side_effect=AssertionError("inspected")
        ):
            self.run_once()


if __name__ == "__main__":
    logging.basicConfig(level=logging.WARNING)
    unittest.main()
