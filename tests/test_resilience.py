"""Daily-use resilience: one bad recording, files left on the recorder, a
long-running installation. Regression tests for the December 2026 review."""
import importlib.util
import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))
import model_profiles  # noqa: E402
import pipeline_config  # noqa: E402
from test_sessions import Fixture, at, load_sessions  # noqa: E402


def load_script(name, config):
    spec = importlib.util.spec_from_file_location(
        f"{name.replace('-', '_')}_resilience", ROOT / "bin" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(pipeline_config, "load", return_value=config):
        spec.loader.exec_module(module)
    return module


class FakeSegment:
    start, end, text = 0, 1, " Hello."


class PickyModel:
    """Transcribes everything except recordings whose name contains "bad"."""
    loaded = 0

    def __init__(self, model_id, **kwargs):
        type(self).loaded += 1

    def transcribe(self, path, **kwargs):
        if "bad" in Path(path).name:
            raise RuntimeError("Invalid data found when processing input")
        return iter([FakeSegment()]), types.SimpleNamespace(duration=1)


class Transcriber:
    """A queue of archived recordings behind symlinks, as ingest leaves it."""

    def __init__(self, root, names, archive=None, **extra):
        self.root = root
        self.archive = archive or root / "archive"
        self.queue = root / "queue"
        self.vault = root / "vault"
        self.state = root / "state.sqlite"
        self.archive.mkdir(exist_ok=True)
        self.queue.mkdir()
        with closing(sqlite3.connect(self.state)) as con:
            con.execute("CREATE TABLE seen (archived_to TEXT, transcribed INTEGER)")
            for name in names:
                audio = self.archive / name
                audio.write_bytes(b"audio")
                os.symlink(audio, self.queue / name)
                con.execute("INSERT INTO seen VALUES (?, 0)", (str(audio),))
            con.commit()
        self.module = load_script("transcribe", {
            "QUEUE_DIR": str(self.queue), "VAULT_DIR": str(self.vault),
            "STATE_DB": str(self.state), "AUDIO_EXTS": "wav",
            "WHISPER_MODEL_PROFILE": "fast", **extra,
        })
        self.progress = {}
        PickyModel.loaded = 0

    def cycle(self, model=PickyModel):
        modules = {"faster_whisper": types.SimpleNamespace(WhisperModel=model) if model else None}
        with mock.patch.dict(sys.modules, modules), \
                mock.patch.object(self.module, "write_progress",
                                  side_effect=lambda **u: self.progress.update(u)), \
                mock.patch.object(self.module, "read_progress",
                                  side_effect=lambda: dict(self.progress)), \
                mock.patch.object(self.module.notify, "send") as send:
            code = self.module.run()
        return code, [call.args[0] for call in send.call_args_list]

    def transcribed(self):
        with closing(sqlite3.connect(self.state)) as con:
            return {Path(path).name: flag
                    for path, flag in con.execute("SELECT archived_to, transcribed FROM seen")}


class OneBadRecordingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_the_other_recordings_are_transcribed_and_the_bad_one_stays_queued(self):
        bench = Transcriber(self.root, ["a.wav", "bad.wav", "c.wav"])

        code, sent = bench.cycle()

        self.assertEqual(code, 0, "one unreadable recording must not fail the cycle")
        self.assertEqual(bench.transcribed(), {"a.wav": 1, "bad.wav": 0, "c.wav": 1})
        self.assertEqual(sorted(path.name for path in bench.queue.iterdir()), ["bad.wav"])
        self.assertEqual(len(list(bench.vault.glob("*.md"))), 2)
        self.assertEqual(sent, ["Transcripts ready"], "no failure notice before it is set aside")
        failure = model_profiles.read_failure(bench.archive / "bad.wav")
        self.assertEqual(failure["attempts"], 1)
        self.assertIn("Invalid data", failure["error"])

    def test_after_three_attempts_it_is_set_aside_with_one_notification(self):
        bench = Transcriber(self.root, ["bad.wav"])

        notices = [bench.cycle()[1] for _ in range(3)]

        self.assertEqual(notices, [[], [], ["A recording could not be transcribed"]])
        self.assertTrue(model_profiles.set_aside(bench.archive / "bad.wav"))

        # From now on the cycle is as cheap as an empty queue: the model library
        # is not even imported (None in sys.modules makes an import fail).
        code, sent = bench.cycle(model=None)
        self.assertEqual((code, sent), (0, []))
        self.assertEqual(bench.progress["phase"], "Queue empty")
        self.assertTrue((bench.queue / "bad.wav").is_symlink(), "still queued for its daily retry")

    def test_a_set_aside_recording_is_tried_again_after_a_day_and_heals(self):
        bench = Transcriber(self.root, ["bad.wav"])
        for _ in range(3):
            bench.cycle()
        record = model_profiles.failure_path(bench.archive / "bad.wav")
        data = json.loads(record.read_text(encoding="utf-8"))
        data["at"] = (datetime.now() - timedelta(hours=25)).isoformat(timespec="seconds")
        record.write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(model_profiles.set_aside(bench.archive / "bad.wav"))

        class FixedModel(PickyModel):  # the cause is gone (an update, a repaired file)
            def transcribe(self, path, **kwargs):
                return iter([FakeSegment()]), types.SimpleNamespace(duration=1)

        code, sent = bench.cycle(model=FixedModel)

        self.assertEqual((code, sent), (0, ["Transcript ready"]))
        self.assertEqual(bench.transcribed(), {"bad.wav": 1})
        self.assertFalse(record.exists(), "the failure record goes once the recording succeeds")
        self.assertEqual(list(bench.queue.iterdir()), [])

    def test_an_unreachable_notes_folder_fails_the_cycle_and_sets_nothing_aside(self):
        # A vault on a network share that is down for five minutes must not cost a day.
        bench = Transcriber(self.root, ["a.wav", "b.wav"])
        blocked = self.root / "vault"
        blocked.write_text("a file where the folder should be", encoding="utf-8")

        for _ in range(4):
            with self.assertRaises(OSError):
                bench.cycle()

        for name in ("a.wav", "b.wav"):
            self.assertIsNone(model_profiles.read_failure(bench.archive / name))
        blocked.unlink()
        code, sent = bench.cycle()
        self.assertEqual((code, sent), (0, ["Transcripts ready"]))
        self.assertEqual(bench.transcribed(), {"a.wav": 1, "b.wav": 1})

    def test_a_recording_that_breaks_partway_through_counts_as_its_own_failure(self):
        class BreaksLater(PickyModel):
            def transcribe(self, path, **kwargs):
                def segments():
                    yield FakeSegment()
                    raise RuntimeError("decoder gave up at 00:41")
                return segments(), types.SimpleNamespace(duration=60)

        bench = Transcriber(self.root, ["a.wav"])
        code, sent = bench.cycle(model=BreaksLater)
        self.assertEqual(code, 0)
        self.assertIn("decoder gave up", model_profiles.read_failure(bench.archive / "a.wav")["error"])
        self.assertEqual(list(bench.vault.glob("*.md")) if bench.vault.exists() else [], [])

    def test_an_empty_queue_does_not_load_the_transcription_library(self):
        bench = Transcriber(self.root, [])
        self.assertEqual(bench.cycle(model=None), (0, []))

    def test_a_recording_under_a_symlinked_archive_folder_is_marked_transcribed(self):
        real = self.root / "disk" / "archive"
        real.mkdir(parents=True)
        link = self.root / "archive"
        link.symlink_to(real)
        bench = Transcriber(self.root, ["a.wav"], archive=link)

        bench.cycle()

        self.assertEqual(bench.transcribed(), {"a.wav": 1},
                         "the stored path goes through the symlink; the flag must still be set")


class ForgetFailuresTests(unittest.TestCase):
    def test_forgetting_failures_puts_a_set_aside_recording_back_in_line(self):
        with tempfile.TemporaryDirectory() as directory:
            bench = Transcriber(Path(directory), ["bad.wav", "ok.wav"])
            for _ in range(3):
                bench.cycle()
            self.assertTrue(model_profiles.set_aside(bench.archive / "bad.wav"))

            self.assertEqual(bench.module.forget_failures(), 0)

            self.assertFalse(model_profiles.set_aside(bench.archive / "bad.wav"))
            self.assertIsNone(model_profiles.read_failure(bench.archive / "bad.wav"))
            self.assertTrue((bench.queue / "bad.wav").is_symlink())


class RedoTests(unittest.TestCase):
    def test_redo_queues_a_finished_recording_for_a_fresh_pass(self):
        with tempfile.TemporaryDirectory() as directory:
            bench = Transcriber(Path(directory), ["20261206-0900_a.wav", "20261207-0900_b.wav"])
            bench.cycle()
            self.assertEqual(list(bench.queue.iterdir()), [])
            self.assertEqual(len(list(bench.vault.glob("*.md"))), 2)

            self.assertEqual(bench.module.redo(["20261206-*"]), 0)

            self.assertEqual([path.name for path in bench.queue.iterdir()], ["20261206-0900_a.wav"])
            self.assertEqual(bench.transcribed(),
                             {"20261206-0900_a.wav": 0, "20261207-0900_b.wav": 1})
            code, sent = bench.cycle()
            self.assertEqual(sent, ["Transcript ready"])
            self.assertEqual(len(list(bench.vault.glob("*.md"))), 3, "the earlier note is kept")
            self.assertEqual(bench.transcribed()["20261206-0900_a.wav"], 1)

    def test_redo_with_no_match_changes_nothing_and_says_so(self):
        with tempfile.TemporaryDirectory() as directory:
            bench = Transcriber(Path(directory), ["a.wav"])
            bench.cycle()
            self.assertEqual(bench.module.redo(["nothing-like-this*"]), 1)
            self.assertEqual(list(bench.queue.iterdir()), [])
            self.assertEqual(bench.transcribed(), {"a.wav": 1})


class DoctorDecodingTests(unittest.TestCase):
    """The doctor decodes a moment of silence, so a decoding library that no
    longer fits (PyAV 19 with faster-whisper 1.2.1) is found at install time."""

    def setUp(self):
        self.doctor = load_script("doctor", {})

    def fake_library(self, decode):
        audio = types.SimpleNamespace(decode_audio=decode)
        return {"faster_whisper": types.SimpleNamespace(audio=audio),
                "faster_whisper.audio": audio}

    def test_a_working_decoder_passes_and_is_given_a_real_wav_file(self):
        seen = []

        def decode(path):
            with open(path, "rb") as handle:
                seen.append(handle.read(4))

        with mock.patch.dict(sys.modules, self.fake_library(decode)):
            self.assertIsNone(self.doctor.decoder_failure())
        self.assertEqual(seen, [b"RIFF"])

    def test_the_pyav_19_break_is_reported_with_its_fix(self):
        def decode(path):
            raise TypeError("open() got an unexpected keyword argument 'metadata_errors'")

        with mock.patch.dict(sys.modules, self.fake_library(decode)):
            failure = self.doctor.decoder_failure()

        self.assertIn("no recording can be transcribed", failure)
        self.assertIn('pip install "av<19"', failure)

    def test_a_missing_library_is_left_to_the_package_check(self):
        with mock.patch.dict(sys.modules, {"faster_whisper": None, "faster_whisper.audio": None}):
            failure = self.doctor.decoder_failure()
        # None in sys.modules raises ImportError, not ModuleNotFoundError: reported.
        self.assertIn("cannot be loaded", failure)

    def test_the_package_declares_the_cap(self):
        for name in ("pyproject.toml", "requirements.txt"):
            self.assertIn("av>=11,<19", (ROOT / name).read_text(encoding="utf-8"), name)


class SessionsWithAFailedRecordingTests(unittest.TestCase):
    def test_a_set_aside_recording_does_not_hold_its_session_back(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(Path(directory))
            fixture.recording(at(9, 10), 10, text="Budget review.")
            broken = fixture.recording(at(9, 25), 5, complete=False, queued=True)
            model_profiles.failure_path(broken).write_text(json.dumps({
                "attempts": model_profiles.MAX_ATTEMPTS, "error": "RuntimeError: Invalid data",
                "at": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
            module = load_sessions(fixture.config)

            written = fixture.run(module)

            self.assertEqual(len(written), 1)
            text = written[0].read_text(encoding="utf-8")
            self.assertIn("recordings: 2", text)
            self.assertIn("could not be transcribed (RuntimeError: Invalid data)", text)
            self.assertIn("Budget review.", text)

    def test_summarize_refreshes_a_note_whose_failed_recording_was_transcribed_since(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(Path(directory), SUMMARY_BACKEND="openrouter", OPENROUTER_API_KEY="k")
            fixture.recording(at(9, 10), 10, text="Budget review.")
            broken = fixture.recording(at(9, 25), 5, complete=False, queued=True)
            model_profiles.failure_path(broken).write_text(json.dumps({
                "attempts": model_profiles.MAX_ATTEMPTS, "error": "RuntimeError: Invalid data",
                "at": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")
            module = load_sessions(fixture.config)
            with mock.patch.object(module, "call_llm", return_value="Half the story."):
                note = fixture.run(module)[0]
            self.assertIn("could not be transcribed", note.read_text(encoding="utf-8"))

            # The daily retry succeeds: the recording is transcribed after all.
            model_profiles.failure_path(broken).unlink()
            (fixture.queue / broken.name).unlink()
            fixture.finish(broken, at(9, 25), 5, text="The roof estimate is four thousand.")
            ident = fixture.rows()[0][0]
            with mock.patch.object(module, "call_llm", return_value="The whole story."):
                fixture.run(module, "summarize_selected", idents=[ident])

            text = note.read_text(encoding="utf-8")
            self.assertIn("The whole story.", text)
            self.assertIn("The roof estimate is four thousand.", text,
                          "its transcript belongs in the note the summary was made from")
            self.assertNotIn("could not be transcribed", text)

    def test_a_recording_that_failed_once_still_holds_the_session(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(Path(directory))
            fixture.recording(at(9, 10), 10)
            retrying = fixture.recording(at(9, 25), 5, complete=False, queued=True)
            model_profiles.failure_path(retrying).write_text(json.dumps({
                "attempts": 1, "error": "x", "at": datetime.now().isoformat()}), encoding="utf-8")
            module = load_sessions(fixture.config)

            self.assertEqual(fixture.run(module), [])

    def test_a_session_without_speech_is_not_sent_to_the_model(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(Path(directory), SUMMARY_BACKEND="openrouter",
                              OPENROUTER_API_KEY="k")
            fixture.recording(at(9, 10), 1, status="no_speech")
            module = load_sessions(fixture.config)

            with mock.patch.object(module, "call_llm") as call_llm:
                written = fixture.run(module)

            call_llm.assert_not_called()
            self.assertIn("no speech was transcribed in this session",
                          written[0].read_text(encoding="utf-8"))

    def test_recordings_already_in_a_session_note_are_not_read_again(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(Path(directory))
            for hour in (9, 12, 15):
                fixture.recording(at(hour, 10), 10)
            module = load_sessions(fixture.config)
            self.assertEqual(len(fixture.run(module)), 3)

            with mock.patch.object(module, "completed_layout",
                                   wraps=module.completed_layout) as looked:
                self.assertEqual(fixture.run(module), [])

            looked.assert_not_called()


class SessionBacklogTests(unittest.TestCase):
    """Items from the September review's backlog (issue 26)."""

    def test_a_long_recording_still_being_transcribed_does_not_split_its_session(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(Path(directory))
            fixture.recording(at(10, 0), 30)
            # Recorded 10:05 to 11:05: its length is unknown until it is transcribed,
            # and placed at its end time it looked like a separate, later session.
            long_one = fixture.recording(at(11, 5), 60, complete=False, queued=True)
            module = load_sessions(fixture.config)

            self.assertEqual(fixture.run(module), [], "the first part must wait for the rest")

            fixture.finish(long_one, at(11, 5), 60)
            written = fixture.run(module)
            self.assertEqual(len(written), 1)
            self.assertIn("recordings: 2", written[0].read_text(encoding="utf-8"))

    def test_a_recording_that_is_neither_done_nor_queued_holds_only_its_own_session(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(Path(directory))
            fixture.recording(at(10, 0), 30)
            fixture.recording(at(13, 0), 5, complete=False, queued=False)  # lost from the queue
            module = load_sessions(fixture.config)
            written = fixture.run(module)
            self.assertEqual(len(written), 1, "the morning session is not held back by it")
            self.assertIn("recordings: 1", written[0].read_text(encoding="utf-8"))

    def test_rebuilding_an_old_day_writes_the_summary_again(self):
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(Path(directory), SUMMARY_BACKEND="openrouter",
                              OPENROUTER_API_KEY="k", SESSION_BACKFILL_DAYS="7")
            fixture.recording(at(9, 30), 30)  # September: far older than seven days
            module = load_sessions(fixture.config)
            with mock.patch.object(module, "call_llm", return_value="The summary.") as call_llm:
                first = fixture.run(module)
                self.assertNotIn("The summary.", first[0].read_text(encoding="utf-8"))
                fixture.run(module, "summarize_selected", idents=[fixture.rows()[0][0]])
                self.assertIn("The summary.", first[0].read_text(encoding="utf-8"))

                rebuilt = fixture.run(module, "rebuild", date="2026-09-05")

            self.assertIn("The summary.", rebuilt[0].read_text(encoding="utf-8"),
                          "a rebuild deleted the summarized note; the new one needs its summary")
            self.assertEqual(call_llm.call_count, 2)


class SummaryRetryTests(unittest.TestCase):
    """A summary that failed (offline, busy service) is tried again by later cycles."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fixture = Fixture(Path(self.tmp.name), SUMMARY_BACKEND="openrouter",
                               OPENROUTER_API_KEY="k")
        self.fixture.recording(at(9, 30), 30)
        self.module = load_sessions(self.fixture.config)

    def state(self):
        with closing(sqlite3.connect(self.fixture.state)) as con:
            return con.execute("SELECT summarized, summary_status, summary_attempts, "
                               "summary_tried_at FROM sessions").fetchone()

    def age_last_attempt(self, minutes):
        stamp = (datetime.now() - timedelta(minutes=minutes)).isoformat(timespec="seconds")
        with closing(sqlite3.connect(self.fixture.state)) as con:
            con.execute("UPDATE sessions SET summary_tried_at=?", (stamp,))
            con.commit()

    def test_a_failed_summary_is_retried_after_its_wait_and_then_fills_the_note(self):
        with mock.patch.object(self.module, "call_llm", side_effect=OSError("no network")) as llm:
            note = self.fixture.run(self.module)[0]
            self.assertEqual(self.state()[:3], (0, "failed", 1))
            self.assertIn("tried again automatically", note.read_text(encoding="utf-8"))

            self.fixture.run(self.module)  # the next minute: too soon
            self.assertEqual(llm.call_count, 1)

            self.age_last_attempt(6)       # past the first five-minute wait, still offline
            self.fixture.run(self.module)
            self.assertEqual((llm.call_count, self.state()[:3]), (2, (0, "failed", 2)))

            self.age_last_attempt(6)       # the second wait is fifteen minutes
            self.fixture.run(self.module)
            self.assertEqual(llm.call_count, 2)

        self.age_last_attempt(16)
        with mock.patch.object(self.module, "call_llm", return_value="Back online.") as llm:
            self.fixture.run(self.module)

        self.assertEqual(self.state()[:3], (1, "ok", 3))
        self.assertIn("Back online.", note.read_text(encoding="utf-8"))
        self.assertEqual([call.args[0] for call in self.fixture.notifications],
                         ["Session summary added"])

    def test_what_was_typed_into_the_note_meanwhile_survives_the_retry(self):
        with mock.patch.object(self.module, "call_llm", side_effect=OSError("no\nnetwork")):
            note = self.fixture.run(self.module)[0]
        text = note.read_text(encoding="utf-8")
        self.assertEqual(sum(line.startswith(self.module.FAILED_MARK) for line in text.split("\n")), 1,
                         "the failure is reported on one line, whatever the error text")
        note.write_text(text.replace("## Recordings", "My own remark, typed in Obsidian.\n\n## Recordings"),
                        encoding="utf-8")
        self.age_last_attempt(6)
        with mock.patch.object(self.module, "call_llm", return_value="Back online."):
            self.fixture.run(self.module)
        text = note.read_text(encoding="utf-8")
        self.assertIn("Back online.", text)
        self.assertIn("My own remark, typed in Obsidian.", text)
        self.assertNotIn("AI summary failed", text)
        self.assertIn("summary_model: openrouter:", text)
        self.assertNotIn("summary_model: none", text)

    def test_what_is_typed_while_the_model_is_answering_survives_too(self):
        with mock.patch.object(self.module, "call_llm", side_effect=OSError("offline")):
            note = self.fixture.run(self.module)[0]
        self.age_last_attempt(6)

        def slow_model(*_args, **_kwargs):
            # The owner saves an edit in Obsidian while the model is still writing.
            text = note.read_text(encoding="utf-8")
            note.write_text(text.replace("## Recordings", "Call Dana back before Friday.\n\n## Recordings"),
                            encoding="utf-8")
            return "Back online."

        with mock.patch.object(self.module, "call_llm", side_effect=slow_model):
            self.fixture.run(self.module)
        text = note.read_text(encoding="utf-8")
        self.assertIn("Back online.", text)
        self.assertIn("Call Dana back before Friday.", text)

    def test_a_notes_folder_that_cannot_be_written_is_not_paid_for_every_minute(self):
        with mock.patch.object(self.module, "call_llm", side_effect=OSError("offline")):
            self.fixture.run(self.module)
        self.age_last_attempt(6)
        with mock.patch.object(self.module, "call_llm", return_value="Paid for.") as llm:
            with mock.patch.object(self.module, "writable", return_value=False):
                for _minute in range(3):
                    self.fixture.run(self.module)
            llm.assert_not_called()
            self.assertEqual(self.state()[:3], (0, "failed", 1), "no attempt was spent")
            # Writable in the probe but not when the summary arrives (the disk filled up).
            self.age_last_attempt(6)
            with mock.patch.object(self.module, "write_private_text", side_effect=OSError("disk full")):
                for _minute in range(3):
                    self.fixture.run(self.module)
            self.assertEqual(llm.call_count, 1, "the attempt counts, so the wait applies")
            self.assertEqual(self.state()[:3], (0, "failed", 2))

    def test_a_new_session_is_not_summarized_into_a_folder_that_cannot_be_written(self):
        self.fixture.recording(at(15, 0), 20)
        with mock.patch.object(self.module, "call_llm", return_value="Paid for.") as llm, \
                mock.patch.object(self.module, "writable", return_value=False):
            self.assertEqual(self.fixture.run(self.module), [])
        llm.assert_not_called()
        self.assertTrue(self.module.writable(self.fixture.vault))
        self.assertEqual([p.name for p in self.fixture.vault.iterdir() if p.name.startswith(".")], [],
                         "the probe leaves nothing behind")
        a_file = self.fixture.vault / "plain-file"
        a_file.write_text("x", encoding="utf-8")
        self.assertFalse(self.module.writable(a_file / "notes"), "a folder that cannot exist")

    def test_a_notes_folder_that_is_away_keeps_the_remaining_attempts(self):
        with mock.patch.object(self.module, "call_llm", side_effect=OSError("offline")):
            note = self.fixture.run(self.module)[0]
        away = self.fixture.vault.with_name("vault-unmounted")
        self.fixture.vault.rename(away)
        self.age_last_attempt(6)
        with mock.patch.object(self.module, "call_llm", return_value="Back.") as llm:
            self.fixture.run(self.module, "retry_due")
            llm.assert_not_called()
            self.assertEqual(self.state()[:3], (0, "failed", 1), "not given up: the drive may come back")
            away.rename(self.fixture.vault)
            self.age_last_attempt(6)
            self.fixture.run(self.module, "retry_due")
        self.assertEqual(self.state()[:3], (1, "ok", 2))
        self.assertIn("Back.", note.read_text(encoding="utf-8"))

    def test_a_note_that_was_renamed_is_given_up_and_said_so(self):
        with mock.patch.object(self.module, "call_llm", side_effect=OSError("offline")):
            note = self.fixture.run(self.module)[0]
        note.rename(note.with_name("Call with the roofer.md"))
        self.age_last_attempt(6)
        with mock.patch.object(self.module, "call_llm", return_value="x") as llm, \
                mock.patch.object(self.module, "log") as log:
            self.fixture.run(self.module, "retry_due")
        llm.assert_not_called()
        self.assertEqual(self.state()[2], self.module.RETRY_LIMIT)
        self.assertTrue(any("renamed or removed" in str(call) for call in log.call_args_list))

    def test_a_note_whose_failure_line_was_removed_is_left_alone_for_good(self):
        with mock.patch.object(self.module, "call_llm", side_effect=OSError("offline")):
            note = self.fixture.run(self.module)[0]
        mine = "# My rewrite of this note\n"
        note.write_text(mine, encoding="utf-8")
        self.age_last_attempt(6)
        with mock.patch.object(self.module, "call_llm", return_value="Unwanted.") as llm:
            self.fixture.run(self.module)
            self.age_last_attempt(60 * 24)
            self.fixture.run(self.module)
        llm.assert_not_called()
        self.assertEqual(note.read_text(encoding="utf-8"), mine)

    def test_it_gives_up_after_the_limit(self):
        with mock.patch.object(self.module, "call_llm", side_effect=OSError("down")) as llm:
            self.fixture.run(self.module)
            for _ in range(10):
                self.age_last_attempt(60 * 24)
                self.fixture.run(self.module)
        self.assertEqual(llm.call_count, self.module.RETRY_LIMIT)
        self.assertEqual(self.state()[:3], (0, "failed", self.module.RETRY_LIMIT))

    def test_a_database_from_before_retries_gains_the_columns_and_is_left_alone(self):
        with closing(sqlite3.connect(self.fixture.state)) as con:
            con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at TEXT, ended_at TEXT, "
                        "members TEXT, note TEXT, summarized INTEGER DEFAULT 0, created_at TEXT)")
            con.execute("INSERT INTO sessions VALUES ('old', '2026-08-01T09:00:00', "
                        "'2026-08-01T09:30:00', '[\"x\"]', '/nowhere/note.md', 0, '2026-08-01T10:00:00')")
            con.commit()
        with mock.patch.object(self.module, "call_llm", return_value="Fine.") as llm:
            self.fixture.run(self.module)
        self.assertEqual(llm.call_count, 1, "only the new session; the old row has no failed status")
        with closing(sqlite3.connect(self.fixture.state)) as con:
            self.assertEqual(con.execute(
                "SELECT summary_status, summary_attempts FROM sessions WHERE id='old'").fetchone(),
                (None, 0))


class HonestOutcomeTests(unittest.TestCase):
    """The panel shows a job as done or failed from its exit code."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fixture = Fixture(Path(self.tmp.name), SUMMARY_BACKEND="openrouter",
                               OPENROUTER_API_KEY="k")
        self.fixture.recording(at(9, 30), 30)
        self.module = load_sessions(self.fixture.config)
        lock = mock.patch.object(self.module, "LOCK_FILE", Path(self.tmp.name) / "sessions.lock")
        lock.start()
        self.addCleanup(lock.stop)
        with mock.patch.object(self.module, "call_llm", side_effect=OSError("offline")):
            self.fixture.run(self.module)
        self.ident = self.fixture.rows()[0][0]

    def main(self, *argv, llm):
        with mock.patch.object(self.module, "call_llm", **llm), \
                mock.patch.object(self.module.notify, "send"):
            return self.module.main(list(argv))

    def test_a_summary_that_fails_is_a_failed_run(self):
        failing = {"side_effect": OSError("bad key")}
        self.assertEqual(self.main("summarize", "--id", self.ident, llm=failing), 1)
        self.assertEqual(self.main("retry", llm=failing), 1)
        self.assertEqual(self.main("summarize", "--id", "no-such-session", llm=failing), 1)

    def test_a_summary_that_works_is_a_successful_run(self):
        self.assertEqual(self.main("summarize", "--id", self.ident, llm={"return_value": "Fine."}), 0)
        self.assertEqual(self.main("retry", llm={"return_value": "Fine."}), 0, "nothing left to do")

    def test_a_summary_asked_for_by_hand_keeps_what_was_typed_into_the_note(self):
        note = Path(self.fixture.rows()[0][2])
        text = note.read_text(encoding="utf-8")
        note.write_text(text.replace("## Recordings", "My own remark.\n\n## Recordings")
                        + "\nFooter remark by me.\n", encoding="utf-8")
        self.assertEqual(self.main("retry", llm={"return_value": "First summary."}), 0)
        text = note.read_text(encoding="utf-8")
        for expected in ("First summary.", "My own remark.", "Footer remark by me.",
                         "summary_model: openrouter:"):
            self.assertIn(expected, text)
        self.assertNotIn("AI summary failed", text)
        # Summarized again: the new summary replaces the old one, the footer stays.
        self.assertEqual(self.main("summarize", "--id", self.ident, llm={"return_value": "Second summary."}), 0)
        text = note.read_text(encoding="utf-8")
        self.assertIn("Second summary.", text)
        self.assertNotIn("First summary.", text)
        self.assertIn("Footer remark by me.", text)
        self.assertEqual(text.count("## Recordings"), 1)

    def test_a_note_rewritten_beyond_recognition_is_written_afresh(self):
        note = Path(self.fixture.rows()[0][2])
        note.write_text("# Only my own words now\n", encoding="utf-8")
        self.assertEqual(self.main("summarize", "--id", self.ident, llm={"return_value": "Fine."}), 0)
        text = note.read_text(encoding="utf-8")
        self.assertIn("Fine.", text)
        self.assertIn("## Combined transcript", text)

    def test_the_summary_section_is_found_by_its_headings_only(self):
        into = self.module.summary_into
        note = "---\nsummary_model: none\n---\n\n## Summary\n\n{}\n\n## Recordings\n\n- one\n"
        for placeholder in ("> AI summary failed (offline). It is tried again", self.module.NO_BACKEND_HINT,
                            "> AI summary skipped: this session ended", "> AI summaries are turned off (x).",
                            "> No AI summary: no speech was transcribed in this session."):
            done = into(note.format(placeholder + "\n\nMine."), "NEW", "tool:m")
            self.assertEqual(done, "---\nsummary_model: tool:m\n---\n\n## Summary\n\nNEW\n\nMine.\n\n"
                                   "## Recordings\n\n- one\n", placeholder)
        self.assertIsNone(into("## Recordings\n\n## Summary\n", "NEW", "m"))
        self.assertIsNone(into("## Summary\n\n## Summary\n\n## Recordings\n", "NEW", "m"))
        self.assertIsNone(into("no headings at all", "NEW", "m"))

    def test_rebuild_waits_while_a_recording_of_the_day_is_queued_again(self):
        self.assertEqual(self.main("summarize", "--id", self.ident, llm={"return_value": "Paid for."}), 0)
        note = Path(self.fixture.rows()[0][2])
        audio = next(self.fixture.archive.glob("*.wav"))
        # `transcribe.py --redo`: the recording waits in the queue for the next cycle.
        (self.fixture.archive / f"{audio.name}.complete.json").unlink()
        (self.fixture.queue / audio.name).symlink_to(audio)
        self.assertEqual(self.main("rebuild", "--date", "2026-09-05", llm={"return_value": "x"}), 1)
        self.assertIn("Paid for.", note.read_text(encoding="utf-8"), "the note and its summary are still there")
        self.assertEqual(len(self.fixture.rows()), 1)

    def test_rebuild_takes_one_real_date_only(self):
        self.assertEqual(self.main("summarize", "--id", self.ident, llm={"return_value": "Paid for."}), 0)
        note = Path(self.fixture.rows()[0][2])
        for wrong in ("2026-09-0", "2026-09", "2026", "2026-13-45", "yesterday", "2026-09-05%"):
            with self.assertRaises(SystemExit, msg=wrong), mock.patch("sys.stderr"):
                self.main("rebuild", "--date", wrong, llm={"return_value": "x"})
            self.assertIn("Paid for.", note.read_text(encoding="utf-8"), wrong)
        self.assertEqual(self.main("rebuild", "--date", "2026-9-5", llm={"return_value": "Again."}), 0)
        self.assertIn("Again.", Path(self.fixture.rows()[0][2]).read_text(encoding="utf-8"))

    def test_rebuild_refuses_to_throw_away_summaries_it_could_not_write_again(self):
        self.assertEqual(self.main("summarize", "--id", self.ident, llm={"return_value": "Paid for."}), 0)
        note = Path(self.fixture.rows()[0][2])
        with mock.patch.object(self.module, "SUMMARIZE", False):
            self.assertEqual(self.main("rebuild", "--date", "2026-09-05", llm={"return_value": "x"}), 1)
        self.assertIn("Paid for.", note.read_text(encoding="utf-8"))
        self.assertEqual(self.main("rebuild", "--date", "2026-09-05", llm={"return_value": "Again."}), 0)
        self.assertIn("Again.", Path(self.fixture.rows()[0][2]).read_text(encoding="utf-8"))


class ConfigLineTests(unittest.TestCase):
    def test_only_a_newline_ends_a_setting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.env"
            path.write_text('SESSION_SUBJECT="roofing\u2028PURGE_DEVICE=1"\r\nAUDIO_EXTS="wav"\n',
                            encoding="utf-8")
            loaded = pipeline_config.load(path)
        self.assertEqual(loaded["SESSION_SUBJECT"], "roofing\u2028PURGE_DEVICE=1")
        self.assertNotIn("PURGE_DEVICE", loaded)
        self.assertEqual(loaded["AUDIO_EXTS"], "wav", "a Windows line ending is tolerated")

    def test_a_value_with_any_line_separator_is_refused(self):
        for separator in ("\n", "\r", "\u2028", "\u2029", "\x0b", "\x0c", "\x85"):
            with self.assertRaises(ValueError, msg=repr(separator)):
                pipeline_config.quote(f"before{separator}after")
            with self.assertRaises(ValueError, msg=repr(separator)):
                pipeline_config.quote(f"trailing{separator}")

    def test_backslashes_and_quotes_survive_a_round_trip(self):
        for value in ("a\\b", 'say "hi"', "ends with \\", '\\"', "C:\\Users\\me", "plain"):
            self.assertEqual(pipeline_config.unquote(pipeline_config.quote(value)), value, repr(value))

    def test_rewriting_a_config_keeps_its_line_count(self):
        setup = load_script("setup", {})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.env"
            path.write_text('# comment\nA="1"\n\nB="2"\n', encoding="utf-8")
            setup.write_config(path, {"B": "3"})
            self.assertEqual(path.read_text(encoding="utf-8"), '# comment\nA="1"\n\nB="3"\n')


class DoctorConfigTests(unittest.TestCase):
    def setUp(self):
        # Loaded plainly: the doctor reads the file named by --config itself.
        spec = importlib.util.spec_from_file_location("doctor_plain", ROOT / "bin" / "doctor.py")
        self.doctor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.doctor)
        self.base = {"ARCHIVE_DIR": "/a", "QUEUE_DIR": "/q", "STATE_DB": "/s/db",
                     "VAULT_DIR": "/v", "AUDIO_EXTS": "wav"}

    def test_an_empty_recorder_folder_with_no_watched_folder_is_refused(self):
        failures = self.doctor.check_config({**self.base, "RECORDER_DIR": ""})
        self.assertTrue(any("RECORDER_DIR is empty" in failure for failure in failures))
        self.assertEqual(self.doctor.check_config({**self.base, "RECORDER_DIR": "",
                                                   "WATCH_DIRS": "/srv/audio"}), [])
        self.assertEqual(self.doctor.check_config(self.base), [], "an absent setting is the default")

    def test_ollama_users_are_told_about_its_short_memory(self):
        warn = self.doctor.ollama_context_warning
        ollama = {**self.base, "SUMMARY_BACKEND": "openai", "LLM_MODEL": "gemma3:12b"}
        self.assertIn("OLLAMA_CONTEXT_LENGTH", " ".join(warn(ollama)), "the default address is Ollama's")
        self.assertTrue(warn({**ollama, "LLM_BASE_URL": "http://localhost:11434/v1"}))
        self.assertEqual(warn({**ollama, "LLM_BASE_URL": "http://127.0.0.1:8080/v1"}), [], "another server")
        self.assertEqual(warn({**self.base, "SUMMARY_BACKEND": "command"}), [])
        self.assertEqual(warn(self.base), [])
        self.assertEqual(self.doctor.check_config(ollama), [], "a warning, never a refusal")

    def run_doctor(self, config_path):
        import io
        output = io.StringIO()
        with mock.patch("shutil.which", return_value="/usr/bin/tool"), \
                mock.patch("importlib.util.find_spec", return_value=object()), \
                mock.patch.object(self.doctor, "decoder_failure", return_value=None), \
                mock.patch("sys.stdout", output):
            code = self.doctor.main(["--config", str(config_path), "--skip-systemd"])
        return code, output.getvalue()

    def test_a_config_that_is_not_utf8_is_diagnosed_not_a_traceback(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.env"
            config_path.write_bytes(b'SESSION_SUBJECT="caf\xe9"\n')
            code, output = self.run_doctor(config_path)
        self.assertEqual(code, 1)
        self.assertIn("is not valid UTF-8 text", output)

    def test_translating_with_the_english_only_model_is_a_warning(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "config.env"
            config_path.write_text("".join(
                f'{key}="{directory}{value}"\n' for key, value in self.base.items()
                if key != "AUDIO_EXTS") + 'AUDIO_EXTS="wav"\nWHISPER_TASK="translate"\n'
                'WHISPER_MODEL_PROFILE="fast"\n', encoding="utf-8")
            code, output = self.run_doctor(config_path)
        self.assertIn("does not translate", output)


class ProgressWindowTests(unittest.TestCase):
    def test_quiet_phases_keep_the_window_longer(self):
        popup = load_script("progress-popup", {})
        self.assertEqual(popup.stale_after({"phase": "Transcribing (Fast)"}), popup.STALE_TIMEOUT)
        self.assertEqual(popup.stale_after({}), popup.STALE_TIMEOUT)
        for phase in ("Loading Fast — Distil Large v3", "Labelling speakers"):
            self.assertEqual(popup.stale_after({"phase": phase}), popup.QUIET_TIMEOUT)


class IngestFastPathTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.record = self.root / "media" / "REC" / "RECORD"
        self.record.mkdir(parents=True)
        self.config = {
            "ARCHIVE_DIR": str(self.root / "archive"), "QUEUE_DIR": str(self.root / "queue"),
            "STATE_DB": str(self.root / "state" / "seen.sqlite"), "AUDIO_EXTS": "wav",
            "RECORDER_DIR": "RECORD", "PURGE_DEVICE": "0",
        }

    def source(self, name, payload=b"recording"):
        path = self.record / name
        path.write_bytes(payload * 1024)
        return path

    def cycle(self, module, removable=True):
        """One ingest run; returns (files hashed from the recorder, settle waits)."""
        hashed, waits = [], []
        real = module.sha256

        def counting(path, *args, **kwargs):
            if self.record in Path(path).parents:
                hashed.append(Path(path).name)
            return real(path, *args, **kwargs)

        with mock.patch.object(module, "MOUNT_ROOTS", [self.root / "media"]), \
                mock.patch.object(module, "write_progress"), \
                mock.patch.object(module, "sha256", counting), \
                mock.patch.object(module, "removable_device", return_value=removable), \
                mock.patch.object(module.time, "sleep", side_effect=waits.append):
            self.assertEqual(module.main(), 0)
        return sorted(hashed), len(waits)

    def mark_transcribed(self):
        with closing(sqlite3.connect(self.config["STATE_DB"])) as con:
            con.execute("UPDATE seen SET transcribed=1")
            con.commit()

    def test_files_left_on_the_recorder_are_not_read_again_every_cycle(self):
        for number in range(5):
            self.source(f"rec{number}.wav", payload=f"take {number} ".encode())
        module = load_script("ingest", self.config)

        hashed, waits = self.cycle(module)
        self.assertEqual(len(hashed), 5)
        self.assertEqual(waits, 1, "one settle wait for the batch, not one per file")

        # Not transcribed yet: the next cycle still checks them (queue repair path).
        hashed, _ = self.cycle(module)
        self.assertEqual(len(hashed), 5)

        self.mark_transcribed()
        hashed, waits = self.cycle(module)
        self.assertEqual((hashed, waits), ([], 0), "nothing to read, nothing to wait for")

    def test_a_changed_or_new_file_is_still_noticed(self):
        self.source("rec0.wav")
        module = load_script("ingest", self.config)
        self.cycle(module)
        self.mark_transcribed()
        self.assertEqual(self.cycle(module)[0], [])

        self.source("rec0.wav", payload=b"a different take")  # same name, new content
        self.source("rec1.wav", payload=b"brand new")
        hashed, waits = self.cycle(module)

        self.assertEqual((hashed, waits), (["rec0.wav", "rec1.wav"], 1))
        with closing(sqlite3.connect(self.config["STATE_DB"])) as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM seen").fetchone()[0], 3)

    def test_a_set_aside_recording_left_on_the_recorder_is_not_read_every_cycle(self):
        self.source("bad.wav")
        module = load_script("ingest", self.config)
        self.cycle(module)
        self.assertEqual(self.cycle(module)[0], ["bad.wav"], "waiting to be transcribed: checked")
        with closing(sqlite3.connect(self.config["STATE_DB"])) as con:
            archived = Path(con.execute("SELECT archived_to FROM seen").fetchone()[0])
        model_profiles.failure_path(archived).write_text(json.dumps({
            "attempts": model_profiles.MAX_ATTEMPTS, "error": "x",
            "at": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")

        self.assertEqual(self.cycle(module), ([], 0))
        self.assertTrue((Path(self.config["QUEUE_DIR"]) / archived.name).is_symlink())

    def test_purging_never_trusts_the_shortcut(self):
        source = self.source("rec0.wav")
        module = load_script("ingest", self.config)
        self.cycle(module)
        self.mark_transcribed()
        self.assertTrue(source.exists())

        purging = load_script("ingest", {**self.config, "PURGE_DEVICE": "1"})
        hashed, _ = self.cycle(purging)

        self.assertEqual(hashed, ["rec0.wav"], "a file is deleted only after a fresh checksum")
        self.assertFalse(source.exists())

    def test_the_kept_drive_is_named_by_its_mount_point(self):
        self.source("rec0.wav")
        module = load_script("ingest", {**self.config, "PURGE_DEVICE": "1"})
        lines = []
        with mock.patch.object(module, "log", side_effect=lines.append):
            self.cycle(module, removable=False)
        kept = [line for line in lines if "not a removable drive" in line]
        self.assertEqual(len(kept), 1)
        self.assertIn(str(self.root / "media" / "REC") + ":", kept[0])


class LogTrimTests(unittest.TestCase):
    def run_cycle(self, root, **env):
        (root / "bin").mkdir(exist_ok=True)
        python = root / "venv" / "bin" / "python"
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_text("#!/usr/bin/env bash\necho \"ran $(basename $1)\"\n", encoding="utf-8")
        python.chmod(python.stat().st_mode | stat.S_IXUSR)
        return subprocess.run(
            ["bash", str(ROOT / "bin" / "run-cycle.sh")], capture_output=True, text=True,
            env=os.environ | {"USB_AUDIO_TRANSCRIBER_ROOT": str(root)} | env, check=False)

    def test_a_log_past_the_limit_is_set_aside_and_a_new_one_starts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "var" / "logs" / "pipeline.log"
            log.parent.mkdir(parents=True)
            log.write_text("old line\n" * 200, encoding="utf-8")

            result = self.run_cycle(root, USB_AUDIO_TRANSCRIBER_LOG_MAX_BYTES="1000")

            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(log.with_name("pipeline.log.1").read_text(encoding="utf-8"),
                             "old line\n" * 200)
            text = log.read_text(encoding="utf-8")
            self.assertNotIn("old line", text)
            self.assertIn("ran ingest.py", text)

    def test_a_small_log_is_appended_to(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            log = root / "var" / "logs" / "pipeline.log"
            log.parent.mkdir(parents=True)
            log.write_text("earlier\n", encoding="utf-8")

            self.run_cycle(root)

            self.assertTrue(log.read_text(encoding="utf-8").startswith("earlier\n"))
            self.assertFalse(log.with_name("pipeline.log.1").exists())


if __name__ == "__main__":
    unittest.main()
