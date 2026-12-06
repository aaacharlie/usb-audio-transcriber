"""Archive housekeeping: old recordings are compressed without losing anything."""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))
import model_profiles  # noqa: E402
from test_resilience import load_script  # noqa: E402

OLD = datetime.now() - timedelta(days=40)
RECENT = datetime.now() - timedelta(days=2)


class Archive:
    """An archive with finished recordings, their sidecars, notes and state rows."""

    def __init__(self, root, **extra):
        self.root = root
        self.archive = root / "archive"
        self.queue = root / "queue"
        self.vault = root / "vault"
        for folder in (self.archive, self.queue, self.vault, root / "state"):
            folder.mkdir()
        self.config = {"ARCHIVE_DIR": str(self.archive), "QUEUE_DIR": str(self.queue),
                       "VAULT_DIR": str(self.vault), "STATE_DB": str(root / "state" / "seen.sqlite"),
                       "AUDIO_EXTS": "wav,mp3", "WHISPER_MODEL_PROFILE": "fast",
                       "ARCHIVE_COMPRESS_DAYS": "30", **extra}
        with closing(sqlite3.connect(self.config["STATE_DB"])) as con:
            con.execute("CREATE TABLE seen (sha256 TEXT PRIMARY KEY, orig_name TEXT, archived_to TEXT, "
                        "bytes INTEGER, imported_at TEXT, transcribed INTEGER DEFAULT 0)")
            con.commit()
        self.count = 0
        self.tool = load_script("housekeeping", self.config)
        self.patches = [mock.patch.object(self.tool, name, root / "state" / f"hk-{name.lower()}")
                        for name in ("STAMP", "LOCK_FILE")]
        for patch in self.patches:
            patch.start()

    def close(self):
        for patch in self.patches:
            patch.stop()

    def recording(self, name, when=OLD, size=100_000, transcribed=1, finished=True):
        self.count += 1
        digest = f"{self.count:064x}"
        audio = self.archive / name
        audio.write_bytes(b"a" * size)
        os.utime(audio, (when.timestamp(), when.timestamp()))
        note = self.vault / f"{name} transcript.md"
        note.write_text(f"---\ntype: transcript\naudio: {audio}\n---\n\nMy own remark.\n", encoding="utf-8")
        if finished:
            for suffix, body in ((".json", '{"segments": []}'), (".txt", "words"),
                                 (".complete.json", json.dumps({"status": "complete", "note": str(note)}))):
                (self.archive / f"{name}{suffix}").write_text(body, encoding="utf-8")
        with closing(sqlite3.connect(self.config["STATE_DB"])) as con:
            con.execute("INSERT INTO seen VALUES (?,?,?,?,?,?)",
                        (digest, name, str(audio), size, "2026-01-01T00:00:00", transcribed))
            con.commit()
        return audio, note, digest

    def run(self, shrink_to=0.05, lengths=(600.0, 600.2), convert_error=None, **kwargs):
        """One housekeeping run with a fake encoder: writes a file `shrink_to` the size."""
        def convert(source, target):
            if convert_error:
                return convert_error
            Path(target).write_bytes(b"o" * max(1, int(Path(source).stat().st_size * shrink_to)))
            return None

        def duration(path):
            return lengths[1] if str(path).endswith(".partial") else lengths[0]

        with mock.patch.object(self.tool, "convert", convert), \
                mock.patch.object(self.tool, "duration", duration), \
                mock.patch.object(self.tool.shutil, "which", return_value="/usr/bin/tool"), \
                mock.patch.object(self.tool, "log"):
            return self.tool.run(self.config, **kwargs)

    def row(self, digest):
        with closing(sqlite3.connect(self.config["STATE_DB"])) as con:
            return con.execute("SELECT archived_to, bytes FROM seen WHERE sha256=?", (digest,)).fetchone()

    def outcome(self, digest):
        with closing(sqlite3.connect(self.config["STATE_DB"])) as con:
            row = con.execute("SELECT outcome FROM housekeeping WHERE sha256=?", (digest,)).fetchone()
        return row[0] if row else None

    def files(self):
        return sorted(path.name for path in self.archive.iterdir())


class CompressionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = Archive(Path(self.tmp.name))
        self.addCleanup(self.box.close)

    def test_an_old_recording_is_compressed_and_everything_follows_it(self):
        audio, note, digest = self.box.recording("20260101-090000_REC1.wav")
        recorded = audio.stat().st_mtime

        self.assertEqual(self.box.run(now_flag=True), 0)

        new = audio.with_suffix(".opus")
        self.assertEqual(self.box.files(), [new.name, new.name + ".complete.json", new.name + ".json",
                                            new.name + ".txt"])
        self.assertEqual(self.box.row(digest), (str(new), 5000))
        self.assertEqual(new.stat().st_mtime, recorded, "the recording's time lives in the file time")
        self.assertEqual(os.stat(new).st_mode & 0o777, 0o600)
        text = note.read_text(encoding="utf-8")
        self.assertIn(f"audio: {new}\n", text)
        self.assertIn("My own remark.", text)
        profile = model_profiles.profiles_for("fast")[0]
        self.assertIsNotNone(model_profiles.completed_layout(new, profile), "still counts as transcribed")
        self.assertEqual(self.box.outcome(digest), "compressed")

    def test_recent_unfinished_queued_and_failed_recordings_are_left_alone(self):
        recent, _, _ = self.box.recording("recent.wav", when=RECENT)
        waiting, _, _ = self.box.recording("waiting.wav", transcribed=0, finished=False)
        unfinished, _, _ = self.box.recording("unfinished.wav", finished=False)
        queued, _, _ = self.box.recording("queued.wav")
        (self.box.queue / queued.name).symlink_to(queued)
        failed, _, _ = self.box.recording("failed.wav")
        model_profiles.failure_path(failed).write_text('{"attempts": 3}', encoding="utf-8")

        self.box.run(now_flag=True)

        for audio in (recent, waiting, unfinished, queued, failed):
            self.assertTrue(audio.exists(), audio.name)
            self.assertFalse(audio.with_suffix(".opus").exists(), audio.name)

    def test_the_original_is_kept_when_the_copy_cannot_be_trusted(self):
        cases = {
            "conversion failed": {"convert_error": "Invalid data found"},
            "length differs": {"lengths": (600.0, 312.0)},
            "length differs ": {"lengths": (600.0, None)},
            "already small": {"shrink_to": 0.9},
        }
        for number, (expected, how) in enumerate(cases.items()):
            audio, note, digest = self.box.recording(f"case{number}.wav")
            self.box.run(now_flag=True, **how)
            self.assertTrue(audio.exists(), expected)
            self.assertEqual(self.box.row(digest)[0], str(audio), expected)
            self.assertEqual(self.box.outcome(digest), "kept: " + expected.strip())
            self.assertIn(f"audio: {audio}\n", note.read_text(encoding="utf-8"))
        leftovers = [name for name in self.box.files() if name.endswith((".partial", ".opus"))]
        self.assertEqual(leftovers, [], "no half-made file is left behind")
        # Decided once: a later run does not try the same recordings again.
        with mock.patch.object(self.box.tool, "compress") as compress:
            self.box.run(now_flag=True)
        compress.assert_not_called()

    def test_a_name_that_is_taken_is_never_overwritten(self):
        audio, _, digest = self.box.recording("REC1.wav")
        other = self.box.archive / "REC1.opus"
        other.write_bytes(b"someone else's file")
        self.box.run(now_flag=True)
        self.assertEqual(other.read_bytes(), b"someone else's file")
        self.assertTrue(audio.exists())
        self.assertEqual(self.box.outcome(digest), "kept: name taken")

    def test_a_run_that_died_after_the_swap_began_is_finished_by_the_next(self):
        audio, note, digest = self.box.recording("REC1.wav")
        real_finish = self.box.tool.finish
        with mock.patch.object(self.box.tool, "finish", side_effect=OSError("power cut")):
            with self.assertRaises(OSError):
                self.box.run(now_flag=True)
        new = audio.with_suffix(".opus")
        self.assertTrue(audio.exists() and new.exists(), "both copies exist; nothing was lost")
        self.assertEqual(self.box.outcome(digest), "converting")
        self.assertEqual(self.box.tool.finish, real_finish)

        self.box.run(now_flag=True)

        self.assertFalse(audio.exists())
        self.assertEqual(self.box.row(digest)[0], str(new))
        self.assertEqual(self.box.outcome(digest), "compressed")
        self.assertTrue((self.box.archive / "REC1.opus.complete.json").exists())
        self.assertIn(f"audio: {new}\n", note.read_text(encoding="utf-8"))

    def test_a_run_that_died_before_the_swap_changes_nothing(self):
        audio, _, digest = self.box.recording("REC1.wav")
        with closing(sqlite3.connect(self.box.config["STATE_DB"])) as con:
            self.box.tool.init_db(con)
            con.execute("INSERT INTO housekeeping VALUES (?,?,?,?,?,?,?)",
                        (digest, str(audio), str(audio.with_suffix(".opus")), "converting", 1, None, "x"))
            con.commit()
            self.box.tool.resume(con, self.box.config)
        self.assertTrue(audio.exists())
        self.assertIsNone(self.box.outcome(digest), "forgotten, so it is simply due again")

    def test_a_note_whose_audio_line_was_edited_is_not_touched(self):
        audio, note, _ = self.box.recording("REC1.wav")
        mine = "---\ntype: transcript\naudio: somewhere else\n---\n\nRewritten by me.\n"
        note.write_text(mine, encoding="utf-8")
        self.box.run(now_flag=True)
        self.assertEqual(note.read_text(encoding="utf-8"), mine)
        self.assertTrue(audio.with_suffix(".opus").exists())

    def test_it_is_off_until_an_age_is_set_and_dry_run_changes_nothing(self):
        audio, _, _ = self.box.recording("REC1.wav")
        self.box.config["ARCHIVE_COMPRESS_DAYS"] = ""
        self.box.run(now_flag=True)
        self.assertTrue(audio.exists())
        self.assertIsNone(self.box.tool.keep_days({"ARCHIVE_COMPRESS_DAYS": "soon"}))
        self.assertIsNone(self.box.tool.keep_days({"ARCHIVE_COMPRESS_DAYS": "0"}))
        self.box.config["ARCHIVE_COMPRESS_DAYS"] = "30"
        self.box.run(dry_run=True)
        self.assertEqual(self.box.files(), ["REC1.wav", "REC1.wav.complete.json", "REC1.wav.json",
                                            "REC1.wav.txt"])

    def test_the_cycle_spends_a_bounded_time_and_comes_back_later(self):
        for number in range(3):
            self.box.recording(f"REC{number}.wav", when=OLD + timedelta(minutes=number))
        self.box.run(budget=0)  # no time left at all
        self.assertEqual(len([n for n in self.box.files() if n.endswith(".opus")]), 0)
        soon = json.loads(self.box.tool.STAMP.read_text(encoding="utf-8"))["next_run"]
        self.assertFalse(self.box.tool.due_now())
        self.assertTrue(self.box.tool.due_now(now=soon + 1))
        self.box.run()
        self.assertEqual(len([n for n in self.box.files() if n.endswith(".opus")]), 3)
        later = json.loads(self.box.tool.STAMP.read_text(encoding="utf-8"))["next_run"]
        self.assertGreater(later - soon, 20 * 3600, "nothing left: the next look is a day away")

    def test_ingest_accepts_the_compressed_copy_as_the_verified_archive(self):
        audio, _, digest = self.box.recording("REC1.wav")
        self.box.run(now_flag=True)
        ingest = load_script("ingest", self.box.config)
        with closing(sqlite3.connect(self.box.config["STATE_DB"])) as con:
            self.assertTrue(ingest.compressed_copy(con, digest, audio.with_suffix(".opus")))
            self.assertFalse(ingest.compressed_copy(con, digest, audio))
            self.assertFalse(ingest.compressed_copy(con, "f" * 64, audio.with_suffix(".opus")))
        with closing(sqlite3.connect(":memory:")) as con:
            self.assertFalse(ingest.compressed_copy(con, digest, audio), "no housekeeping table yet")


@unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg and ffprobe")
class RealEncoderTests(unittest.TestCase):
    def test_a_real_wav_becomes_a_much_smaller_opus_of_the_same_length(self):
        encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True,
                                  text=True, check=False).stdout
        if "libopus" not in encoders:
            self.skipTest("this ffmpeg has no libopus")
        with tempfile.TemporaryDirectory() as directory:
            box = Archive(Path(directory))
            self.addCleanup(box.close)
            audio, _, digest = box.recording("REC1.wav")
            subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                            "sine=frequency=440:duration=20", "-ar", "44100", str(audio)], check=True)
            os.utime(audio, (OLD.timestamp(), OLD.timestamp()))
            before = audio.stat().st_size
            with mock.patch.object(box.tool, "log"):
                self.assertEqual(box.tool.run(box.config, now_flag=True), 0)
            new = audio.with_suffix(".opus")
            self.assertTrue(new.exists() and not audio.exists())
            self.assertLess(new.stat().st_size, before * 0.2)
            self.assertTrue(box.tool.same_length(20.0, box.tool.duration(new)))


if __name__ == "__main__":
    unittest.main()
