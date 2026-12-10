"""The 1.3 features: turbo model, vocabulary, thread cap, model removal."""
import importlib.util
import io
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))
import model_profiles  # noqa: E402
from test_resilience import FakeSegment, Transcriber, load_script  # noqa: E402


class TurboProfileTests(unittest.TestCase):
    def test_turbo_is_a_profile_of_its_own(self):
        (turbo,) = model_profiles.profiles_for("turbo")
        self.assertEqual(turbo.model_id, "large-v3-turbo")
        self.assertEqual(model_profiles.cache_path_for(turbo, "/c").name,
                         "models--mobiuslabsgmbh--faster-whisper-large-v3-turbo")
        self.assertEqual([p.key for p in model_profiles.profiles_for("both")], ["fast", "accurate"],
                         "the A/B comparison is unchanged")
        self.assertEqual([p.key for p in model_profiles.profiles_for("all")],
                         ["fast", "turbo", "accurate"])
        self.assertEqual(model_profiles.profiles_for_config({"WHISPER_MODEL_PROFILE": "turbo"}), (turbo,))
        with self.assertRaisesRegex(ValueError, "fast, turbo, accurate, or both"):
            model_profiles.profiles_for("huge")

    def test_the_recording_is_transcribed_with_the_turbo_model(self):
        loaded = []

        class Model:
            def __init__(self, model_id, **kwargs):
                loaded.append(model_id)

            def transcribe(self, path, **kwargs):
                return iter([FakeSegment()]), types.SimpleNamespace(duration=1)

        with tempfile.TemporaryDirectory() as directory:
            bench = Transcriber(Path(directory), ["a.wav"], WHISPER_MODEL_PROFILE="turbo")
            bench.cycle(model=Model)
            note = next(bench.vault.glob("*.md")).read_text(encoding="utf-8")
        self.assertEqual(loaded, ["large-v3-turbo"])
        self.assertIn("model: large-v3-turbo", note)
        self.assertIn("model_profile: turbo", note)

    def test_the_doctor_accepts_turbo_and_every_tool_offers_it(self):
        doctor = load_script("doctor", {})
        base = {"ARCHIVE_DIR": "/a", "QUEUE_DIR": "/q", "STATE_DB": "/s/db", "VAULT_DIR": "/v",
                "AUDIO_EXTS": "wav"}
        self.assertEqual(doctor.check_config({**base, "WHISPER_MODEL_PROFILE": "turbo"}), [])
        for name in ("bin/model-cache.py", "bin/benchmark-models.py", "bin/panel.py", "bin/app.py",
                     "panel/index.html", "config.example.env", "docs/model-profiles.md"):
            self.assertIn("turbo", (ROOT / name).read_text(encoding="utf-8"), name)


class VocabularyAndThreadsTests(unittest.TestCase):
    def run_with(self, **config):
        seen = {}

        class Model:
            def __init__(self, model_id, **kwargs):
                seen["model"] = kwargs

            def transcribe(self, path, **kwargs):
                seen["transcribe"] = kwargs
                return iter([FakeSegment()]), types.SimpleNamespace(duration=1)

        with tempfile.TemporaryDirectory() as directory:
            bench = Transcriber(Path(directory), ["a.wav"], **config)
            bench.cycle(model=Model)
        return seen

    def test_your_terms_are_given_to_the_model_as_one_line(self):
        seen = self.run_with(WHISPER_VOCABULARY=" Marisol Okafor,  Elm Street,\tescrow ")
        self.assertEqual(seen["transcribe"]["hotwords"], "Marisol Okafor, Elm Street, escrow")

    def test_without_terms_the_model_gets_no_hint(self):
        self.assertNotIn("hotwords", self.run_with()["transcribe"])
        self.assertNotIn("hotwords", self.run_with(WHISPER_VOCABULARY="   ")["transcribe"])

    def test_the_distilled_model_does_not_carry_text_over_between_windows(self):
        # With it carried over, distil-large-v3 repeated phrases on long recordings.
        self.assertIs(self.run_with(WHISPER_MODEL_PROFILE="fast")["transcribe"]["condition_on_previous_text"],
                      False)
        for profile in ("turbo", "accurate"):
            self.assertNotIn("condition_on_previous_text",
                             self.run_with(WHISPER_MODEL_PROFILE=profile)["transcribe"], profile)
        custom = self.run_with(WHISPER_MODEL_PROFILE="", WHISPER_MODEL="distil-small.en")["transcribe"]
        self.assertIs(custom["condition_on_previous_text"], False)
        benchmark = (ROOT / "bin" / "benchmark-models.py").read_text(encoding="utf-8")
        self.assertIn("**decoding_options(profile)", benchmark, "the benchmark measures what the pipeline runs")

    def test_the_thread_setting_caps_the_processor_use(self):
        self.assertEqual(self.run_with(WHISPER_THREADS="2")["model"]["cpu_threads"], 2)

    def test_thread_count_falls_back_to_every_thread(self):
        transcribe = load_script("transcribe", {"QUEUE_DIR": "/q", "VAULT_DIR": "/v", "STATE_DB": "/s",
                                               "AUDIO_EXTS": "wav"})
        for setting in ("", "0", "-3", "many", None):
            self.assertEqual(transcribe.thread_count(setting or "", available=16), 16, repr(setting))
        self.assertEqual(transcribe.thread_count("6", available=16), 6)
        self.assertEqual(transcribe.thread_count("64", available=16), 16, "never more than the machine has")

    def test_the_doctor_checks_the_thread_setting(self):
        doctor = load_script("doctor", {})
        base = {"ARCHIVE_DIR": "/a", "QUEUE_DIR": "/q", "STATE_DB": "/s/db", "VAULT_DIR": "/v",
                "AUDIO_EXTS": "wav"}
        self.assertEqual(doctor.check_config({**base, "WHISPER_THREADS": "8"}), [])
        self.assertEqual(doctor.check_config({**base, "WHISPER_THREADS": ""}), [])
        self.assertEqual(doctor.check_config({**base, "WHISPER_THREADS": "all"}),
                         ["WHISPER_THREADS must be a positive integer or empty"])

    def test_the_panel_offers_both_settings(self):
        panel = load_script("panel", {})
        self.assertLessEqual({"WHISPER_VOCABULARY", "WHISPER_THREADS"}, panel.KNOWN_KEYS)
        self.assertEqual(panel.DEFAULTS["WHISPER_THREADS"], "")


class ModelRemovalTests(unittest.TestCase):
    """huggingface_hub 2.x keeps large files in a store shared by all models, so
    deleting the model's own folder frees almost nothing."""

    def setUp(self):
        spec = importlib.util.spec_from_file_location("model_cache", ROOT / "bin" / "model-cache.py")
        self.tool = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.tool)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.folder = model_profiles.cache_path_for(model_profiles.TURBO, self.root)
        (self.folder / "snapshots").mkdir(parents=True)
        self.shared = self.root / "blobs" / "b5" / "big"
        self.shared.parent.mkdir(parents=True)
        self.shared.write_bytes(b"x" * 100)

    def remove(self, hub):
        with mock.patch.dict(sys.modules, {"huggingface_hub": hub}), \
                mock.patch.object(self.tool, "hub_cache_root", return_value=self.root), \
                redirect_stdout(io.StringIO()) as out:
            self.tool.remove("turbo")
        return out.getvalue()

    def test_the_library_is_asked_to_delete_so_the_shared_files_go_too(self):
        asked = []

        def scan_cache_dir(root):
            def delete_revisions(*hashes):
                asked.extend(hashes)
                return types.SimpleNamespace(execute=lambda: self.shared.unlink())
            repo = types.SimpleNamespace(repo_id=model_profiles.TURBO.cache_repo, repo_type="model",
                                         revisions=[types.SimpleNamespace(commit_hash="abc123")])
            return types.SimpleNamespace(repos=[repo], delete_revisions=delete_revisions)

        output = self.remove(types.SimpleNamespace(scan_cache_dir=scan_cache_dir))
        self.assertEqual(asked, ["abc123"])
        self.assertFalse(self.shared.exists())
        self.assertFalse(self.folder.exists(), "what the library leaves of the folder is removed")
        self.assertIn("Removed", output)

    def test_without_a_usable_library_the_folder_is_still_removed(self):
        def scan_cache_dir(root):
            raise RuntimeError("no such function in this version")

        output = self.remove(types.SimpleNamespace(scan_cache_dir=scan_cache_dir))
        self.assertFalse(self.folder.exists())
        self.assertIn("Removed", output)


if __name__ == "__main__":
    unittest.main()
