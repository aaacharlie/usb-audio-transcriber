"""Tests that hold earlier fixes in place.

A review in December 2026 found that these September fixes could be reverted
without any test failing. Each test here fails when its fix is undone (checked
by undoing each one). Suggested by @hamids-ai-automations on issue 26.
"""
import json
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))
import pipeline_config  # noqa: E402
from test_resilience import FakeSegment, Transcriber, load_script  # noqa: E402
from test_sessions import Fixture, at, load_sessions  # noqa: E402


class RecorderScanPins(unittest.TestCase):
    def scan(self, names):
        with tempfile.TemporaryDirectory() as directory:
            record = Path(os.fsencode(directory).decode()) / "RECORD"
            record.mkdir()
            for name in names:
                with open(os.path.join(os.fsencode(str(record)), name if isinstance(name, bytes)
                                       else os.fsencode(name)), "wb") as handle:
                    handle.write(b"x" * 9000)
            ingest = load_script("ingest", {"ARCHIVE_DIR": directory + "/a", "QUEUE_DIR": directory + "/q",
                                            "STATE_DB": directory + "/s", "AUDIO_EXTS": "wav",
                                            "RECORDER_DIR": "RECORD"})
            with mock.patch.object(ingest, "log"):
                return [path.name for path in ingest.scan_mount(Path(directory))]

    def test_dot_files_on_the_recorder_are_not_recordings(self):
        # "._foo.wav" is the shadow file macOS leaves beside every file on a FAT drive.
        self.assertEqual(self.scan(["._foo.wav", ".foo.wav", "foo.wav"]), ["foo.wav"])

    def test_a_name_that_is_not_valid_utf8_is_skipped_on_the_recorder(self):
        self.assertEqual(self.scan([b"caf\xe9.wav", "good.wav"]), ["good.wav"])


class AudioExtensionPins(unittest.TestCase):
    def test_the_transcriber_accepts_every_spelling_of_the_extension_list(self):
        class Model:
            def __init__(self, *args, **kwargs):
                pass

            def transcribe(self, path, **kwargs):
                return iter([FakeSegment()]), types.SimpleNamespace(duration=1)

        for spelling in ("mp3,.wav", "MP3, WAV", "mp3 , wav", " .mp3 , .wav "):
            with tempfile.TemporaryDirectory() as directory:
                bench = Transcriber(Path(directory), ["a.wav"], AUDIO_EXTS=spelling)
                bench.cycle(model=Model)
                self.assertEqual(bench.transcribed(), {"a.wav": 1}, repr(spelling))


class SessionLayoutPins(unittest.TestCase):
    def test_a_recording_finished_under_the_other_profile_setting_is_still_read(self):
        # Transcribed while the profile was "both" (files named audio.fast.json);
        # the profile is "fast" now, which names them audio.json.
        with tempfile.TemporaryDirectory() as directory:
            fixture = Fixture(Path(directory))
            audio = fixture.recording(at(9, 30), 30, complete=False)
            fixture.finish(audio, at(9, 30), 30, comparison=True, text="Roof estimate.")
            with closing(sqlite3.connect(fixture.state)) as con:
                con.execute("UPDATE seen SET transcribed=1")
                con.commit()
                (record,) = load_sessions(fixture.config).load_recordings(con)
        self.assertTrue(record["complete"])
        self.assertEqual(len(record["segments"]), 2, "its transcript, not an empty stand-in")
        self.assertEqual(record["duration"], 1800.0)


class RawConfigPins(unittest.TestCase):
    def test_the_panel_reads_a_value_with_escaped_quotes_as_it_was_meant(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.env"
            path.write_text('SUMMARY_COMMAND="gemini -p \\"$(cat {prompt_file})\\""\n'
                            'SESSION_SUBJECT="back\\\\slash"\nVAULT_DIR="~/Notes"\n', encoding="utf-8")
            values = load_script("panel", {}).raw_config(path)
        self.assertEqual(values["SUMMARY_COMMAND"], 'gemini -p "$(cat {prompt_file})"')
        self.assertEqual(values["SESSION_SUBJECT"], "back\\slash")
        self.assertEqual(values["VAULT_DIR"], "~/Notes", "and never expands what it reads")


class ProgressFilePins(unittest.TestCase):
    def test_each_writer_uses_a_temporary_name_of_its_own(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "state" / "progress.json"
            written = []
            real = Path.write_text

            def spy(self, *args, **kwargs):
                written.append(self.name)
                return real(self, *args, **kwargs)

            with mock.patch.object(pipeline_config, "PROGRESS_PATH", target), \
                    mock.patch.object(Path, "write_text", spy), \
                    mock.patch.object(pipeline_config.os, "getpid", return_value=4242):
                pipeline_config.write_progress(active=True)
            self.assertEqual(written, [".progress.json.4242.tmp"],
                             "two writers sharing one .tmp name trip over each other")
            self.assertEqual(json.loads(target.read_text(encoding="utf-8"))["active"], True)

    def test_the_progress_window_text_stays_on_one_line(self):
        popup = load_script("progress-popup", {})
        text = popup.message({"phase": "Transcribing (Fast)", "active": True, "detected_files": 3,
                              "imported_files": 2, "total_files": 2, "files_completed": 1,
                              "current_file": "REC001.wav", "eta_seconds": 90})
        self.assertNotIn("\n", text, "zenity reads its input line by line")
        for part in ("Transcribing (Fast)", "3 audio file(s)", "1/2", "REC001.wav", "1m 30s"):
            self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
