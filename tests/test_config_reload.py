"""Settings are read where they are used, not only when a script is loaded.

Two defects from the September review's backlog (issue 26) had one cause:
config.env was read once, at import. The control panel's recorder count kept
using the settings it started with, and a config that could not be read killed
the transcriber before anything could report the failure. The diagnosis, the
configure() approach, and the test plan below came from @hamids-ai-automations.
"""
import importlib
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))
import pipeline_config  # noqa: E402
from test_resilience import FakeSegment, Transcriber, load_script  # noqa: E402


def base(root, **extra):
    return {"ARCHIVE_DIR": f"{root}/archive", "QUEUE_DIR": f"{root}/queue",
            "STATE_DB": f"{root}/state/seen.sqlite", "VAULT_DIR": f"{root}/vault",
            "AUDIO_EXTS": "wav", **extra}


class IngestConfigureTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for folder, names in (("A", ["a1.wav"]), ("B", ["b1.wav", "b2.wav"])):
            (self.root / "media" / "REC" / folder).mkdir(parents=True)
            for name in names:
                (self.root / "media" / "REC" / folder / name).write_bytes(b"x" * 9000)
        self.ingest = load_script("ingest", base(self.root, RECORDER_DIR="A"))
        self.ingest.MOUNT_ROOTS = [self.root / "media"]

    def test_the_recorder_folder_follows_a_new_configuration(self):
        self.assertEqual([p.name for p in self.ingest.find_candidates()], ["a1.wav"])
        self.ingest.configure(base(self.root, RECORDER_DIR="B", PURGE_DEVICE="1", AUDIO_EXTS="wav,mp3",
                                   WATCH_DIRS=f"{self.root}/sync"))
        self.assertEqual(self.ingest.RECORDER_DIR, "B")
        self.assertEqual([p.name for p in self.ingest.find_candidates()], ["b1.wav", "b2.wav"])
        self.assertTrue(self.ingest.PURGE)
        self.assertEqual(self.ingest.EXTS, {"wav", "mp3"})
        self.assertEqual(self.ingest.WATCH_DIRS, [self.root / "sync"])

    def test_a_configuration_that_cannot_be_read_changes_nothing(self):
        before = (self.ingest.CFG, self.ingest.ARCHIVE, self.ingest.RECORDER_DIR, self.ingest.EXTS)
        with self.assertRaises(KeyError):
            self.ingest.configure({"RECORDER_DIR": "B", "QUEUE_DIR": "/elsewhere"})  # no ARCHIVE_DIR
        self.assertEqual((self.ingest.CFG, self.ingest.ARCHIVE, self.ingest.RECORDER_DIR,
                          self.ingest.EXTS), before, "half-applied settings would be worse than old ones")

    def test_without_an_argument_the_file_is_read_again(self):
        self.ingest.load.return_value = base(self.root, RECORDER_DIR="B")
        self.ingest.configure()
        self.assertEqual(self.ingest.RECORDER_DIR, "B")


class RecorderWatchTests(unittest.TestCase):
    """The control panel's count of recordings on the recorder (panel.py)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        for folder, names in (("A", ["a1.wav"]), ("B", ["b1.wav", "b2.wav"])):
            (self.root / "media" / "REC" / folder).mkdir(parents=True)
            for name in names:
                (self.root / "media" / "REC" / folder / name).write_bytes(b"x" * 9000)
        self.config = self.root / "config.env"
        self.write("A")
        # The watch imports the real `ingest` module by name.
        sys.modules.pop("ingest", None)
        with mock.patch.object(pipeline_config, "load", return_value=base(self.root, RECORDER_DIR="A")):
            self.ingest = importlib.import_module("ingest")
        self.addCleanup(sys.modules.pop, "ingest", None)
        self.ingest.MOUNT_ROOTS = [self.root / "media"]
        self.panel = load_script("panel", {})
        real_load = pipeline_config.load
        for patch in (mock.patch.object(self.panel, "CFG_PATH", self.config),
                      mock.patch.object(self.panel, "load", lambda path=None: real_load(self.config))):
            patch.start()
            self.addCleanup(patch.stop)
        self.watch = self.panel.RecorderWatch()

    def write(self, folder, extra=""):
        self.config.write_text("".join(f'{k}="{v}"\n' for k, v in base(self.root, RECORDER_DIR=folder).items())
                               + extra, encoding="utf-8")

    def count(self):
        self.watch._scan()
        return self.watch.value

    def test_the_count_follows_a_changed_recorder_folder_without_a_restart(self):
        self.assertEqual(self.count(), 1)
        self.write("B", extra="# saved from the Settings page\n")
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.ingest.RECORDER_DIR, "B")

    def test_the_file_is_read_again_only_when_it_changed(self):
        self.count()
        with mock.patch.object(self.ingest, "configure", wraps=self.ingest.configure) as configure:
            self.count()
            self.count()
            configure.assert_not_called()
            self.write("B", extra="# changed\n")
            self.count()
            configure.assert_called_once()

    def test_a_broken_file_gives_no_count_and_is_picked_up_once_repaired(self):
        self.assertEqual(self.count(), 1)
        self.config.write_text("AUDIO_EXTS=\n", encoding="utf-8")  # no folders at all
        self.assertIsNone(self.count(), "a count from settings that are no longer there would mislead")
        self.assertEqual(self.ingest.RECORDER_DIR, "A", "the old settings stay until new ones can be read")
        self.write("B", extra="# repaired\n")
        self.assertEqual(self.count(), 2)

    def test_the_signature_changes_with_the_file(self):
        first = self.panel.config_signature(self.config)
        self.write("A", extra="# one more line\n")
        self.assertNotEqual(self.panel.config_signature(self.config), first)
        self.assertIsNone(self.panel.config_signature(self.root / "missing.env"))


class TranscriberConfigTests(unittest.TestCase):
    """A config the transcriber cannot use is a reported failure, not a silent crash."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_bad_setting_is_reported_like_any_other_failure(self):
        bench = Transcriber(Path(self.tmp.name), ["a.wav"], VAD_MIN_SILENCE_MS="twelve")
        self.assertIsInstance(bench.module.CONFIG_ERROR, ValueError,
                              "loading the script must survive, so that run() can report")
        with mock.patch.object(bench.module, "write_progress",
                               side_effect=lambda **u: bench.progress.update(u)), \
                mock.patch.object(bench.module, "read_progress", side_effect=lambda: dict(bench.progress)), \
                mock.patch.object(bench.module.notify, "send") as send:
            for _ in range(3):  # the timer comes back every minute
                with self.assertRaisesRegex(ValueError, "twelve"):
                    bench.module.run()
        self.assertEqual(send.call_count, 1, "announced once, not every minute")
        self.assertEqual(send.call_args.args[0], "Transcription failed")
        self.assertEqual((bench.progress["active"], bench.progress["phase"]), (False, "Transcription failed"))
        self.assertIn("twelve", bench.progress["failure"])
        self.assertEqual(bench.transcribed(), {"a.wav": 0})

    def test_a_language_whisper_does_not_know_is_the_settings_fault_not_the_recordings(self):
        bench = Transcriber(Path(self.tmp.name), ["a.wav", "b.wav"], WHISPER_LANG="English")
        self.assertIsInstance(bench.module.CONFIG_ERROR, ValueError)
        with mock.patch.object(bench.module, "write_progress",
                               side_effect=lambda **u: bench.progress.update(u)), \
                mock.patch.object(bench.module, "read_progress", side_effect=lambda: dict(bench.progress)), \
                mock.patch.object(bench.module.notify, "send") as send:
            for _ in range(4):  # more cycles than it takes to set a recording aside
                with self.assertRaisesRegex(ValueError, "WHISPER_LANG"):
                    bench.module.run()
        self.assertEqual(send.call_count, 1)
        self.assertEqual(list(bench.archive.glob("*.failed.json")), [],
                         "no recording is charged with it, so none waits a day once it is corrected")
        for spelling, read_as in (("EN", "en"), (" en ", "en"), ("", None), ("yue", "yue")):
            good = Transcriber(Path(tempfile.mkdtemp(dir=self.tmp.name)), [], WHISPER_LANG=spelling)
            self.assertIsNone(good.module.CONFIG_ERROR, spelling)
            self.assertEqual(good.module.LANG, read_as)

    def test_the_doctor_refuses_the_same_language_so_the_panel_cannot_save_it(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("doctor_lang", ROOT / "bin" / "doctor.py")
        doctor = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(doctor)
        base = {"ARCHIVE_DIR": "/a", "QUEUE_DIR": "/q", "STATE_DB": "/s/db", "VAULT_DIR": "/v",
                "AUDIO_EXTS": "wav"}
        for wrong in ("English", "en-US", "auto", "jp", "cn"):
            self.assertTrue(any("WHISPER_LANG" in f for f in doctor.check_config({**base, "WHISPER_LANG": wrong})),
                            wrong)
        for fine in ("en", "EN", "", "ja", "zh"):
            self.assertEqual(doctor.check_config({**base, "WHISPER_LANG": fine}), [], fine)

    def test_the_language_list_is_the_librarys_own(self):
        try:
            from faster_whisper.tokenizer import _LANGUAGE_CODES
        except Exception:
            self.skipTest("faster-whisper is not installed here")
        import model_profiles
        self.assertEqual(set(_LANGUAGE_CODES), set(model_profiles.LANGUAGE_CODES))

    def test_a_folder_that_cannot_be_written_is_announced_once_not_every_minute(self):
        bench = Transcriber(Path(self.tmp.name), ["a.wav"])
        pids = iter(range(30163, 30200))

        def cannot_write():
            # write_private_text names its temporary file after the process, so
            # the error text differs on every one-minute cycle.
            raise PermissionError(13, "Permission denied",
                                  f"/vault/.2026-12-09 1200 transcript.md.{next(pids)}.tmp")

        with mock.patch.object(bench.module, "main", side_effect=cannot_write), \
                mock.patch.object(bench.module, "write_progress",
                                  side_effect=lambda **u: bench.progress.update(u)), \
                mock.patch.object(bench.module, "read_progress", side_effect=lambda: dict(bench.progress)), \
                mock.patch.object(bench.module.notify, "send") as send:
            for _ in range(3):
                with self.assertRaises(PermissionError):
                    bench.module.run()
        self.assertEqual(send.call_count, 1)
        self.assertIn("transcript.md.tmp", bench.progress["failure"])

    def test_a_repaired_config_is_picked_up_by_the_next_run(self):
        bench = Transcriber(Path(self.tmp.name), ["a.wav"], MAP_WINDOW_CHARS="lots")
        bench.progress.update(failure="ValueError: old", failure_notified_at="2026-01-01T00:00:00")
        repaired = dict(bench.module.load.return_value, MAP_WINDOW_CHARS="80000", WHISPER_THREADS="2")
        bench.module.load.return_value = repaired

        class Model:
            def __init__(self, model_id, **kwargs):
                self.threads = kwargs["cpu_threads"]
                Model.seen = self.threads

            def transcribe(self, path, **kwargs):
                return iter([FakeSegment()]), types.SimpleNamespace(duration=1)

        code, sent = bench.cycle(model=Model)
        self.assertEqual((code, sent), (0, ["Transcript ready"]))
        self.assertIsNone(bench.module.CONFIG_ERROR)
        self.assertEqual(Model.seen, 2, "the new settings are the ones in use")
        self.assertIsNone(bench.progress["failure"])

    def test_the_other_commands_report_the_bad_config_too(self):
        bench = Transcriber(Path(self.tmp.name), [], SUMMARY_BACKEND="telepathy")
        for command in (bench.module.forget_failures, lambda: bench.module.redo(["*"])):
            with self.assertRaisesRegex(ValueError, "telepathy"):
                command()

    def test_a_good_config_is_not_read_twice(self):
        bench = Transcriber(Path(self.tmp.name), [])
        calls = bench.module.load.call_count
        bench.cycle(model=None)
        self.assertEqual(bench.module.load.call_count, calls)

    def test_a_failed_configure_keeps_the_settings_it_had(self):
        bench = Transcriber(Path(self.tmp.name), [], WHISPER_THREADS="3")
        with self.assertRaises(ValueError):
            bench.module.configure(dict(bench.module.CFG, WHISPER_THREADS="9", VAD_MIN_SILENCE_MS="x"))
        self.assertEqual(bench.module.THREADS, 3)


class ProgressWindowTests(unittest.TestCase):
    """While a cycle keeps failing, the queue alone must not reopen the window every minute."""

    def setUp(self):
        self.popup = load_script("progress-popup", {})

    def test_normally_it_opens_as_soon_as_work_is_queued(self):
        self.assertTrue(self.popup.worth_opening({"active": True, "phase": "Queued for transcription"}))
        self.assertFalse(self.popup.worth_opening({"active": False, "phase": "Queue empty"}))
        self.assertFalse(self.popup.worth_opening({}))

    def test_after_a_failure_it_waits_for_real_transcription(self):
        failed = {"active": True, "failure": "ValueError: twelve"}
        for phase in ("Queued for transcription", "Loading Fast — Distil Large v3", "", None):
            self.assertFalse(self.popup.worth_opening({**failed, "phase": phase}), phase)
        for phase in ("Transcribing (Fast — Distil Large v3)", "Labelling speakers"):
            self.assertTrue(self.popup.worth_opening({**failed, "phase": phase}), phase)

    def test_it_keeps_waiting_only_while_the_model_is_loading_again(self):
        failed = {"active": True, "failure": "OSError: offline"}
        self.assertTrue(self.popup.still_trying({**failed, "phase": "Loading Turbo — Whisper Large v3 Turbo"}))
        self.assertFalse(self.popup.still_trying({**failed, "phase": "Queued for transcription"}))
        self.assertFalse(self.popup.still_trying({"active": True, "phase": "Loading x"}), "no failure on record")
        self.assertFalse(self.popup.still_trying({**failed, "active": False, "phase": "Loading x"}))

    def run_main(self, states):
        """main() against a scripted sequence of progress states; returns whether zenity was started."""
        sequence = iter(states)
        last = [states[-1]]

        def read():
            try:
                last[0] = next(sequence)
            except StopIteration:
                pass
            return last[0]

        clock = [0.0]

        def sleep(seconds):
            clock[0] += seconds

        with mock.patch.object(self.popup, "load", return_value={"HEADLESS": "0"}), \
                mock.patch.object(self.popup, "read_progress", read), \
                mock.patch.object(self.popup.shutil, "which", return_value="/usr/bin/zenity"), \
                mock.patch.object(self.popup.time, "sleep", sleep), \
                mock.patch.object(self.popup.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(self.popup.subprocess, "Popen") as popen:
            popen.return_value.poll.return_value = 0  # the window closes at once
            self.popup.main()
        return popen.called

    def test_a_cycle_that_keeps_failing_opens_no_window(self):
        queued = {"active": True, "phase": "Queued for transcription", "failure": "ValueError: twelve"}
        failed_again = {"active": False, "phase": "Transcription failed", "failure": "ValueError: twelve"}
        self.assertFalse(self.run_main([queued, queued, failed_again]))

    def test_once_the_cause_is_fixed_the_window_comes_back_even_after_a_long_model_load(self):
        failure = {"active": True, "failure": "OSError: offline"}
        loading = {**failure, "phase": "Loading Fast — Distil Large v3"}
        states = [{**failure, "phase": "Queued for transcription"}] + [loading] * 60 \
            + [{**failure, "phase": "Transcribing (Fast — Distil Large v3)"}]
        self.assertTrue(self.run_main(states), "a minute of loading is longer than the usual 8 s wait")

    def test_after_a_failure_a_long_model_download_still_gets_its_window(self):
        failure = {"active": True, "failure": "OSError: offline"}
        loading = {**failure, "phase": "Loading Accurate — Whisper Large v3"}
        twenty_minutes = [loading] * (20 * 60)
        states = twenty_minutes + [{**failure, "phase": "Transcribing (Accurate — Whisper Large v3)"}]
        self.assertTrue(self.run_main(states), "the first transcription after the fix must not run unseen")

    def test_a_healthy_cycle_is_unchanged(self):
        self.assertTrue(self.run_main([{"active": True, "phase": "Queued for transcription"}]))
        self.assertFalse(self.run_main([{"active": False, "phase": "No recordings found"}]))


if __name__ == "__main__":
    unittest.main()
