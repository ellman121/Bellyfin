"""Unit tests for bellyfin.py using a fake ffsubsync.

Run from the repo root:  python3 -m unittest discover -s tests -v
"""

import importlib.util
import json
import os
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bellyfin"))
spec = importlib.util.spec_from_file_location("bellyfin", ROOT / "bellyfin" / "bellyfin.py")
bellyfin = importlib.util.module_from_spec(spec)
sys.modules["bellyfin"] = bellyfin
spec.loader.exec_module(bellyfin)

# Mimics ffsubsync's CLI and log lines. FAKE_MODE: ok | low | fail | zero | negative
FAKE = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import os, sys
    args = sys.argv[1:]
    src, out = args[args.index("-i") + 1], args[args.index("-o") + 1]
    mode = os.environ.get("FAKE_MODE", "ok")
    log = sys.stderr.write
    if mode == "fail":
        log("ERROR:ffsubsync:failed to sync %s\\n" % src); sys.exit(0)
    offset = {"ok": 3.0, "low": 45.0, "zero": 0.05, "negative": -2.5}[mode]
    log("INFO:ffsubsync:score: 12.000\\n")
    log("INFO:ffsubsync:offset seconds: %.3f\\n" % offset)
    log("INFO:ffsubsync:framerate scale factor: 1.000\\n")
    if mode == "low":
        log("WARNING:ffsubsync:low-quality alignment (offset 45.0s exceeds 30.0s); leaving subtitles unmodified\\n")
    with open(src) as f, open(out, "w") as g:
        g.write(f.read() if mode == "low" else "SYNCED\\n" + f.read())
    """
)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.media = base / "media"
        self.media.mkdir()
        self.state = base / "state.json"
        fake = base / "ffsubsync"
        fake.write_text(FAKE)
        fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
        bellyfin.FFSUBSYNC = str(fake)
        bellyfin.UNDO_FILE = base / "config" / "undo-renames.sh"
        bellyfin.HISTORY_FILE = base / "config" / "run-history.log"
        os.environ["FAKE_MODE"] = "ok"
        self.options = dict(bellyfin.DEFAULTS, media_paths=[str(self.media)], dry_run=False)

    def tearDown(self):
        self.tmp.cleanup()

    def make(self, rel, text="1\n00:00:01,000 --> 00:00:02,000\nhi\n"):
        p = self.media / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def run_once(self, **overrides):
        return bellyfin.run(dict(self.options, **overrides), state_path=self.state)

class SyncTest(Base):
    # -- matching ---------------------------------------------------------

    def test_matches_language_and_forced_tags(self):
        self.make("Movie (2020)/Movie (2020).mkv", "")
        for name in ["Movie (2020).srt", "Movie (2020).en.srt", "Movie (2020).de.forced.srt"]:
            self.make(f"Movie (2020)/{name}")
        self.make("Movie (2020)/Other.en.srt")  # no matching name
        jobs = list(bellyfin.find_jobs(self.media, ["mkv", "mp4"], ["srt"], fuzzy=False))
        self.assertEqual(sorted(j.subtitle.name for j in jobs),
                         ["Movie (2020).de.forced.srt", "Movie (2020).en.srt", "Movie (2020).srt"])

    def test_dots_in_title_and_case_insensitive_extension(self):
        self.make("Mr.Robot.S01E01.MP4", "")
        self.make("Mr.Robot.S01E01.en.srt")
        (job,) = bellyfin.find_jobs(self.media, ["mp4"], ["srt"])
        self.assertEqual(job.video.name, "Mr.Robot.S01E01.MP4")

    def test_bracket_and_dash_tags(self):
        self.make("Film (2019)/Film (2019).mp4", "")
        names = ["Film (2019)[Subs][English].srt", "Film (2019) [Eng][Subs].srt",
                 "Film (2019) - English.srt", "Film (2019)_eng.srt"]
        for name in names:
            self.make(f"Film (2019)/{name}")
        jobs = list(bellyfin.find_jobs(self.media, ["mp4"], ["srt"]))
        self.assertEqual(sorted(j.subtitle.name for j in jobs), sorted(names))
        self.assertTrue(all(j.video.name == "Film (2019).mp4" for j in jobs))

    def test_longest_video_name_wins_and_needs_separator(self):
        for v in ["Movie.mkv", "Movie 2.mkv", "Show S01E1.mkv"]:
            self.make(v, "")
        self.make("Movie 2[Eng].srt"); self.make("Movie.en.srt"); self.make("Show S01E10.srt")
        pairs = {j.subtitle.name: j.video.name
                 for j in bellyfin.find_jobs(self.media, ["mkv"], ["srt"])}
        self.assertEqual(pairs, {"Movie 2[Eng].srt": "Movie 2.mkv", "Movie.en.srt": "Movie.mkv"})

    def test_fuzzy_single_video_folder(self):
        self.make("Video File/video file [2010]dvdrip.avi", "")
        self.make("Video File/video file[2010][Subs][English].srt")
        (job,) = bellyfin.find_jobs(self.media, ["avi"], ["srt"])
        self.assertEqual(job.video.name, "video file [2010]dvdrip.avi")
        self.assertEqual(list(bellyfin.find_jobs(self.media, ["avi"], ["srt"], fuzzy=False)), [])

    def test_fuzzy_series_folder(self):
        for v in ["The Lord of the Rings - The Fellowship of the Ring (2001).mkv",
                  "The Lord of the Rings - The Two Towers (2002).mkv",
                  "The Lord of the Rings - The Return of the King (2003).mkv"]:
            self.make(f"LOTR/{v}", "")
        expected = {
            "LOTR.Two.Towers.eng.srt": "Two Towers",
            "Return of the King[Subs][English].srt": "Return of the King",
            "Fellowship.2001.EN.srt": "Fellowship",
        }
        for sub in expected:
            self.make(f"LOTR/{sub}")
        self.make("LOTR/lord.of.the.rings[eng].srt")  # ambiguous: shared words only
        pairs = {j.subtitle.name: j.video.name for j in bellyfin.find_jobs(self.media, ["mkv"], ["srt"])}
        self.assertEqual(set(pairs), set(expected))
        for sub, fragment in expected.items():
            self.assertIn(fragment, pairs[sub])

    def test_fuzzy_respects_episode_codes(self):
        self.make("Season 1/Show S01E01 Pilot.mkv", "")
        self.make("Season 1/show.s01e02.eng.srt")  # its video is missing
        self.make("Season 1/Show - s01e01 [Eng].srt")
        pairs = {j.subtitle.name: j.video.name for j in bellyfin.find_jobs(self.media, ["mkv"], ["srt"])}
        self.assertEqual(pairs, {"Show - s01e01 [Eng].srt": "Show S01E01 Pilot.mkv"})

    def test_prefix_match_beats_fuzzy(self):
        self.make("Movie.mkv", ""); self.make("Movie Extended.mkv", "")
        self.make("Movie.extended.srt")  # prefix says Movie.mkv, words would say Extended
        (job,) = bellyfin.find_jobs(self.media, ["mkv"], ["srt"])
        self.assertEqual(job.video.name, "Movie.mkv")

    def test_ignore_marker_skips_folder_and_subfolders(self):
        self.make("Kids/.ignore", "")
        self.make("Kids/a.mp4", ""); self.make("Kids/a.srt")
        self.make("Kids/Deeper/b.mp4", ""); self.make("Kids/Deeper/b.srt")
        self.make("Films/c.mp4", ""); self.make("Films/c.srt")
        jobs = list(bellyfin.find_jobs(self.media, ["mp4"], ["srt"]))
        self.assertEqual([j.subtitle.name for j in jobs], ["c.srt"])

    def test_ignore_marker_in_root(self):
        self.make(".ignore", "")
        self.make("Films/c.mp4", ""); self.make("Films/c.srt")
        self.assertEqual(list(bellyfin.find_jobs(self.media, ["mp4"], ["srt"])), [])

    def test_summary_and_history(self):
        self.make("a.mp4", ""); self.make("a.srt")
        with self.assertLogs("bellyfin", level="INFO") as logs:
            self.run_once()
        text = "\n".join(logs.output)
        self.assertIn("Finished in", text)
        self.assertIn("1 subtitles shifted", text)
        self.assertNotIn("failed", text)  # zero rows are left out
        self.run_once(dry_run=True)
        history = bellyfin.HISTORY_FILE.read_text().splitlines()
        self.assertEqual(len(history), 2)
        self.assertIn("1 shifted", history[0])
        self.assertIn("0 subtitles would be checked", history[1])  # already handled
        self.assertTrue(history[1].endswith("[dry run]"))

    def test_history_is_capped(self):
        bellyfin.HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        bellyfin.HISTORY_FILE.write_text("old\n" * (bellyfin.HISTORY_MAX_LINES + 5))
        self.run_once()
        lines = bellyfin.HISTORY_FILE.read_text().splitlines()
        self.assertEqual(len(lines), bellyfin.HISTORY_MAX_LINES)
        self.assertIn("nothing", bellyfin.summary_lines(
            dict.fromkeys(["renamed", "rename_planned", "synced", "in_sync", "low_quality",
                           "failed", "skipped"], 0), 0.1, False, False)[1])

    def test_skips_hidden_dirs_and_backups(self):
        self.make(".trash/a.mp4", ""); self.make(".trash/a.srt")
        self.make("b.mp4", ""); self.make("b.srt.orig")
        self.assertEqual(list(bellyfin.find_jobs(self.media, ["mp4"], ["srt"])), [])

    # -- state and outcomes -------------------------------------------------

    def test_sync_writes_backup_and_skips_next_time(self):
        self.make("a.mp4", "")
        sub = self.make("a.srt")
        counts = self.run_once()
        self.assertEqual(counts["synced"], 1)
        self.assertTrue(sub.read_text().startswith("SYNCED"))
        self.assertFalse((self.media / "a.srt.orig").read_text().startswith("SYNCED"))
        self.assertEqual(self.run_once()["skipped"], 1)
        rec = json.loads(self.state.read_text())["files"][str(sub)]
        self.assertEqual((rec["status"], rec["offset"]), ("synced", 3.0))

    def test_replaced_subtitle_is_synced_again_and_backup_updated(self):
        self.make("a.mp4", "")
        sub = self.make("a.srt")
        self.run_once()
        sub.write_text("new original from user\n")
        os.utime(sub, ns=(1, 1))  # guarantee a different fingerprint
        self.assertEqual(self.run_once()["synced"], 1)
        self.assertEqual((self.media / "a.srt.orig").read_text(), "new original from user\n")

    def test_dry_run_changes_nothing_and_skips_ffsubsync(self):
        os.environ["FAKE_MODE"] = "fail"  # would count as failed if ffsubsync ran
        self.make("a.mp4", "")
        sub = self.make("a.srt")
        before = sub.read_text()
        counts = self.run_once(dry_run=True)
        self.assertEqual((counts["sync_planned"], counts["failed"]), (1, 0))
        self.assertEqual(sub.read_text(), before)
        self.assertFalse(self.state.exists())
        self.assertFalse((self.media / "a.srt.orig").exists())

    def test_small_offset_left_untouched(self):
        os.environ["FAKE_MODE"] = "zero"
        self.make("a.mp4", "")
        sub = self.make("a.srt")
        before = sub.read_text()
        self.assertEqual(self.run_once()["in_sync"], 1)
        self.assertEqual(sub.read_text(), before)
        self.assertEqual(self.run_once()["skipped"], 1)

    def test_negative_offset_is_applied(self):
        os.environ["FAKE_MODE"] = "negative"
        self.make("a.mp4", "")
        sub = self.make("a.srt")
        self.assertEqual(self.run_once()["synced"], 1)
        self.assertTrue(sub.read_text().startswith("SYNCED"))

    def test_low_quality_left_untouched_and_not_retried(self):
        os.environ["FAKE_MODE"] = "low"
        self.make("a.mp4", "")
        sub = self.make("a.srt")
        before = sub.read_text()
        self.assertEqual(self.run_once()["low_quality"], 1)
        self.assertEqual(sub.read_text(), before)
        self.assertEqual(self.run_once()["skipped"], 1)
        self.assertEqual(self.run_once(retry_failed=True)["low_quality"], 1)

    def test_failure_retried_when_video_changes(self):
        os.environ["FAKE_MODE"] = "fail"
        video = self.make("a.mp4", "")
        self.make("a.srt")
        self.assertEqual(self.run_once()["failed"], 1)
        self.assertEqual(self.run_once()["skipped"], 1)
        video.write_text("re-encoded")
        os.environ["FAKE_MODE"] = "ok"
        self.assertEqual(self.run_once()["synced"], 1)

    def test_exclude_pattern(self):
        self.make("Keep/a.mp4", ""); self.make("Keep/a.srt")
        self.make("Skip/b.mp4", ""); self.make("Skip/b.srt")
        counts = self.run_once(exclude=["*/Skip/*"])
        self.assertEqual(counts["synced"], 1)

    def test_max_runtime_stops_early_and_resumes(self):
        for n in "abc":
            self.make(f"{n}.mp4", ""); self.make(f"{n}.srt")
        bellyfin.time_monotonic_real = bellyfin.time.monotonic
        ticks = iter(range(0, 10_000, 100))  # each call advances 100 s
        bellyfin.time.monotonic = lambda: next(ticks)
        try:
            first = self.run_once(max_runtime_minutes=3)
        finally:
            bellyfin.time.monotonic = bellyfin.time_monotonic_real
        self.assertLess(first["synced"], 3)
        second = self.run_once()
        self.assertEqual(first["synced"] + second["synced"], 3)


class OptionsTest(unittest.TestCase):
    def load(self, data):
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
            json.dump(data, f)
        try:
            return bellyfin.load_options(Path(f.name))
        finally:
            os.unlink(f.name)

    def test_sections_map_to_internal_names(self):
        o = self.load({"schedule": {"times": ["3:05", "23:30"], "dry_run": False},
                       "library": {"media_paths": ["/media/x"]},
                       "image_subtitles": {"enabled": True, "location": "next_to_video"}})
        self.assertEqual(o["schedule_times"], ["03:05", "23:30"])
        self.assertFalse(o["dry_run"])
        self.assertEqual(o["media_paths"], ["/media/x"])
        self.assertTrue(o["strip_image_subtitles"])
        self.assertEqual(o["image_subtitle_location"], "next_to_video")
        self.assertTrue(o["sync_subtitles"])  # default

    def test_old_flat_settings_still_read(self):
        o = self.load({"media_paths": ["/media/old"], "rename_files": False, "dry_run": False})
        self.assertEqual((o["media_paths"], o["rename_files"], o["dry_run"]),
                         (["/media/old"], False, False))

    def test_bad_times_dropped(self):
        with self.assertLogs("bellyfin", level="ERROR"):
            o = self.load({"schedule": {"times": ["03:30", "25:00", "soon", "03:30"]}})
        self.assertEqual(o["schedule_times"], ["03:30"])

    def test_next_run(self):
        from datetime import datetime
        now = datetime(2026, 12, 2, 4, 0)
        self.assertEqual(bellyfin.next_run(now, ["03:30", "22:00"]), datetime(2026, 12, 2, 22, 0))
        self.assertEqual(bellyfin.next_run(now, ["03:30"]), datetime(2026, 12, 3, 3, 30))
        self.assertEqual(bellyfin.next_run(datetime(2026, 12, 2, 3, 30), ["03:30"]),
                         datetime(2026, 12, 3, 3, 30))


class RenameTest(Base):
    def names(self, rel=""):
        return sorted(p.name for p in (self.media / rel).iterdir())

    def test_dry_run_only_plans_renames(self):
        self.make("F/video file [2010]dvdrip.avi", "")
        self.make("F/video file[2010][Subs][English].srt")
        before = self.names("F")
        counts = self.run_once(dry_run=True)
        self.assertEqual(counts["rename_planned"], 2)
        self.assertEqual(self.names("F"), before)

    def test_apply_renames_video_sidecars_and_subtitle_then_undo(self):
        self.make("F/video file [2010]dvdrip.avi", "")
        self.make("F/video file [2010]dvdrip.nfo", "")
        self.make("F/video file [2010]dvdrip-poster.jpg", "")
        self.make("F/video file[2010][Subs][English].srt")
        before = self.names("F")
        counts = self.run_once()
        self.assertEqual(counts["renamed"], 4)
        self.assertEqual(self.names("F"), [
            "video file (2010)-poster.jpg", "video file (2010).avi", "video file (2010).nfo",
            "video file (2010).srt", "video file (2010).srt.orig",
        ])
        # the subtitle was synced under its new name, and stays done after the rename
        rec = json.loads(self.state.read_text())["files"]
        self.assertEqual(list(rec), [str(self.media / "F" / "video file (2010).srt")])
        self.assertEqual(self.run_once()["skipped"], 1)
        # the undo script restores every original name (backup excluded: it was new)
        subprocess.run(["sh", str(bellyfin.UNDO_FILE)], check=True)
        restored = self.names("F")
        self.assertEqual([n for n in restored if not n.endswith(".orig")], before)

    def test_languages_and_flags(self):
        self.make("S/Spirited Away [2001].mkv", "")
        self.make("S/Spirited Away [2001][Jpn].srt")
        self.make("S/Spirited Away [2001][Eng].srt")
        self.make("S/Spirited Away [2001][Eng][Forced].srt")
        self.run_once()
        self.assertEqual([n for n in self.names("S") if not n.endswith(".orig")], [
            "Spirited Away (2001).forced.srt", "Spirited Away (2001).ja.srt",
            "Spirited Away (2001).mkv", "Spirited Away (2001).srt",
        ])

    def test_untagged_language_option(self):
        self.make("S/Film [1999].mkv", "")
        self.make("S/Film [1999][English].srt")
        self.make("S/Film [1999][German].srt")
        self.run_once(untagged_language="de")
        self.assertIn("Film (1999).en.srt", self.names("S"))
        self.assertIn("Film (1999).srt", self.names("S"))

    def test_conflict_skips_whole_group(self):
        self.make("C/Film [1999] dvdrip.mkv", "")
        self.make("C/Film [1999][English].srt")
        self.make("C/Film [1999][Eng].srt")  # both would become "Film (1999).srt"
        before = self.names("C")
        self.assertEqual(self.run_once(dry_run=True)["renamed"], 0)
        self.run_once()
        self.assertEqual([n for n in self.names("C") if not n.endswith(".orig")], before)

    def test_episodes_keep_video_name(self):
        self.make("T/Show.S01E02.720p.mkv", "")
        self.make("T/Show.S01E02.720p.Japanese.srt")
        self.run_once()
        self.assertIn("Show.S01E02.720p.mkv", self.names("T"))
        self.assertIn("Show.S01E02.720p.ja.srt", self.names("T"))

    def test_series_folder(self):
        for v in ["The Lord of the Rings - The Two Towers (2002) 1080p.mkv",
                  "The Lord of the Rings - The Return of the King (2003) 1080p.mkv"]:
            self.make(f"L/{v}", "")
        self.make("L/LOTR.Two.Towers.eng.srt")
        self.make("L/Return.of.the.King.2003.JPN.srt")
        self.run_once()
        self.assertEqual([n for n in self.names("L") if not n.endswith(".orig")], [
            "The Lord of the Rings - The Return of the King (2003).ja.srt",
            "The Lord of the Rings - The Return of the King (2003).mkv",
            "The Lord of the Rings - The Two Towers (2002).mkv",
            "The Lord of the Rings - The Two Towers (2002).srt",
        ])

    def test_renaming_off(self):
        self.make("F/video file [2010]dvdrip.avi", "")
        self.assertEqual(self.run_once(rename_files=False)["rename_planned"], 0)


if __name__ == "__main__":
    unittest.main()
