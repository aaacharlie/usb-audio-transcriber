import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
import pipeline_config


def load_panel():
    spec = importlib.util.spec_from_file_location("panel_for_test", ROOT / "bin" / "panel.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FAKE_SCRIPT = """import json, sys
from pathlib import Path
Path(sys.argv[0]).with_suffix(".argv").write_text(json.dumps(sys.argv[1:]))
print("fake ran")
"""
FAKE_SEARCH = """import json, sys
from pathlib import Path
Path(sys.argv[0]).with_suffix(".argv").write_text(json.dumps(sys.argv[1:]))
print(json.dumps([{"audio": "/a/x.wav", "note": "/v/2026-09-05 0930 transcript.md",
                   "segment_index": 0, "start_seconds": 12.0, "recorded_at": "2026-09-05T09:30:00",
                   "speaker": "Speaker 1", "text": "the [roof] [leak]"}]))
"""


class PanelFixture:
    """A temp installation: config, vault, archive, state database, fake scripts."""

    def __init__(self, directory, **extra):
        self.root = Path(directory)
        self.vault = self.root / "vault"
        self.archive = self.root / "archive"
        self.queue = self.root / "queue"
        self.state = self.root / "state" / "seen.sqlite"
        for d in (self.vault, self.archive, self.queue, self.state.parent):
            d.mkdir(parents=True, exist_ok=True)
        self.config_path = self.root / "config.env"
        lines = {
            "ARCHIVE_DIR": str(self.archive), "QUEUE_DIR": str(self.queue),
            "STATE_DB": str(self.state), "VAULT_DIR": str(self.vault),
            "AUDIO_EXTS": "wav", "WHISPER_MODEL_PROFILE": "fast",
            "OPENROUTER_API_KEY": "sk-secret", "SESSION_SUBJECT": "",
        }
        lines.update(extra)
        self.config_path.write_text(
            "# test config\n" + "".join(f'{k}="{v}"\n' for k, v in lines.items()), encoding="utf-8")
        self.config_path.chmod(0o600)
        self.bin = self.root / "fakebin"
        self.bin.mkdir()
        for name in ("sessions.py", "search.py", "doctor.py", "model-cache.py"):
            (self.bin / name).write_text(FAKE_SEARCH if name == "search.py" else FAKE_SCRIPT,
                                         encoding="utf-8")
        with closing(sqlite3.connect(self.state)) as con:
            con.execute("CREATE TABLE seen (sha256 TEXT PRIMARY KEY, orig_name TEXT, archived_to TEXT, "
                        "bytes INTEGER, imported_at TEXT, transcribed INTEGER DEFAULT 0)")
            con.execute("CREATE TABLE sessions (id TEXT PRIMARY KEY, started_at TEXT, ended_at TEXT, "
                        "members TEXT, note TEXT, summarized INTEGER DEFAULT 0, created_at TEXT)")
            con.commit()

    def add_session(self, ident="abc123", summarized=1, model="openrouter:m"):
        note = self.vault / "2026-09-05 0900 session.md"
        note.write_text(f"---\ndate: 2026-09-05\nsummary_model: {model}\n---\n\n# Session\n\n## Summary\n\nGreat.\n",
                        encoding="utf-8")
        with closing(sqlite3.connect(self.state)) as con:
            con.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
                        (ident, "2026-09-05T09:00:00", "2026-09-05T10:10:00", json.dumps(["d1", "d2"]),
                         str(note), summarized, "2026-09-05T10:11:00"))
            con.commit()
        return note

    def add_recording(self, complete=True):
        audio = self.archive / "20260905-093000_rec1.wav"
        audio.write_bytes(b"audio" * 10)
        note = self.vault / "2026-09-05 0930 transcript.md"
        note.write_text("# note", encoding="utf-8")
        if complete:
            for suffix, body in ((".json", "{}"), (".txt", "hi"),
                                 (".complete.json", json.dumps({"status": "complete", "note": str(note)}))):
                (self.archive / f"{audio.name}{suffix}").write_text(body, encoding="utf-8")
        with closing(sqlite3.connect(self.state)) as con:
            con.execute("INSERT INTO seen VALUES (?,?,?,?,?,?)",
                        ("d1", "rec1.wav", str(audio), 50, "2026-09-05T09:31:00", 1))
            con.commit()
        return audio, note


class PanelServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.fx = PanelFixture(self.tmp.name)
        self.panel = load_panel()
        real_load = pipeline_config.load
        self.patches = [
            mock.patch.object(self.panel, "load",
                              side_effect=lambda path=None: real_load(path or self.fx.config_path)),
            mock.patch.object(self.panel, "CFG_PATH", self.fx.config_path),
            mock.patch.object(self.panel, "TOKEN_FILE", self.fx.root / "state" / "panel-token"),
            mock.patch.object(self.panel, "LOG_FILE", self.fx.root / "pipeline.log"),
            mock.patch.object(self.panel, "VERSION_FILE", self.fx.root / "VERSION"),
            mock.patch.object(self.panel, "BIN", self.fx.bin),
            mock.patch.object(self.panel.shutil, "which", return_value=None),
        ]
        for p in self.patches:
            p.start()
        (self.fx.root / "VERSION").write_text("v9.9.9\n", encoding="utf-8")
        self.server = self.panel.make_server("127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.token = self.server.token

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def request(self, path, method="GET", body=None, token=True, extra=None):
        headers = {"X-Requested-With": "panel"}
        if token:
            headers["X-Panel-Token"] = self.token
        headers.update(extra or {})
        data = json.dumps(body).encode("utf-8") if body is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as reply:
                return reply.status, reply.read().decode("utf-8"), reply.headers
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode("utf-8"), error.headers

    def wait_jobs(self):
        for _ in range(100):
            status, body, _ = self.request("/api/jobs")
            jobs = json.loads(body)
            if jobs and all(j["status"] != "running" for j in jobs):
                return jobs
            time.sleep(0.05)
        self.fail("jobs did not finish")

    def test_token_gate(self):
        status, body, _ = self.request("/api/status", token=False)
        self.assertEqual(status, 401)
        status, body, _ = self.request("/", token=False)
        self.assertEqual(status, 401)
        self.assertIn("private link", body)
        status, body, _ = self.request("/health", token=False)
        self.assertEqual(status, 200)
        status, body, _ = self.request("/", extra={"X-Panel-Token": "wrong"}, token=False)
        self.assertEqual(status, 401)
        status, body, _ = self.request("/")
        self.assertEqual(status, 200)
        self.assertIn("USB Audio Transcriber", body)
        self.assertIn("view-settings", body)
        self.assertEqual(os.stat(self.fx.root / "state" / "panel-token").st_mode & 0o777, 0o600)

    def test_token_in_the_link_becomes_a_cookie(self):
        # A page that moves on to "/", not a redirect: after a redirect a browser
        # withholds the SameSite=Strict cookie when the link was clicked on another site.
        status, body, headers = self.request(f"/?token={self.token}", token=False)
        self.assertEqual(status, 200)
        self.assertIn("panel_token=", headers.get("Set-Cookie", ""))
        self.assertIn("HttpOnly", headers.get("Set-Cookie", ""))
        self.assertIn("SameSite=Strict", headers.get("Set-Cookie", ""))
        self.assertIn('http-equiv="refresh" content="0;url=/"', body)
        self.assertNotIn(self.token, body)
        self.assertNotIn("view-settings", body, "the panel itself is served only at /")
        status, body, _ = self.request("/?token=wrong", token=False)
        self.assertEqual(status, 401)
        status, body, _ = self.request("/", token=False, extra={"Cookie": f"panel_token={self.token}"})
        self.assertEqual(status, 200)

    def test_a_one_time_link_works_once_and_expires(self):
        status, body, _ = self.request("/api/nonce", method="POST", body={})
        nonce = json.loads(body)["nonce"]
        status, body, headers = self.request(f"/?nonce={nonce}", token=False)
        self.assertEqual(status, 200)
        self.assertIn("panel_token=", headers.get("Set-Cookie", ""))
        status, body, _ = self.request(f"/?nonce={nonce}", token=False)
        self.assertEqual(status, 401, "a one-time link is spent after its first use")

        status, body, _ = self.request("/api/nonce", method="POST", body={})
        stale = json.loads(body)["nonce"]
        with mock.patch.object(self.panel.time, "monotonic",
                               return_value=time.monotonic() + self.panel.NONCE_LIFETIME + 5):
            status, body, _ = self.request(f"/?nonce={stale}", token=False)
        self.assertEqual(status, 401, "an unused one-time link expires")

    def test_the_same_job_pressed_twice_runs_once(self):
        slow = self.fx.bin / "sessions.py"
        slow.write_text("import sys, time\nprint('working', flush=True)\ntime.sleep(1.5)\n", encoding="utf-8")
        status, first, _ = self.request("/api/jobs", method="POST", body={"kind": "retry", "params": {}})
        status, second, _ = self.request("/api/jobs", method="POST", body={"kind": "retry", "params": {}})
        self.assertEqual(json.loads(first)["id"], json.loads(second)["id"])
        status, other, _ = self.request("/api/jobs", method="POST", body={"kind": "index", "params": {}})
        self.assertNotEqual(json.loads(other)["id"], json.loads(first)["id"], "a different job still starts")
        jobs = self.wait_jobs()
        self.assertEqual(len(jobs), 2)
        status, again, _ = self.request("/api/jobs", method="POST", body={"kind": "index", "params": {}})
        self.assertNotIn(json.loads(again)["id"], [job["id"] for job in jobs], "finished: may run again")
        self.wait_jobs()

    def test_notes_stay_readable_after_the_notes_folder_is_changed(self):
        session_note = self.fx.add_session()
        audio, transcript_note = self.fx.add_recording()
        outsider = self.fx.root / "elsewhere" / "private.md"
        outsider.parent.mkdir()
        outsider.write_text("# not ours", encoding="utf-8")
        new_vault = self.fx.root / "new-vault"
        new_vault.mkdir()
        status, body, _ = self.request("/api/config", method="POST",
                                       body={"values": {"VAULT_DIR": str(new_vault)}})
        self.assertEqual(status, 200, body)
        for note in (session_note, transcript_note):
            status, body, _ = self.request("/api/note?path=" + urllib.parse.quote(str(note)))
            self.assertEqual(status, 200, f"{note.name}: {body}")
        status, body, _ = self.request("/api/note?path=" + urllib.parse.quote(str(outsider)))
        self.assertEqual(status, 403, "a file the pipeline never wrote stays out of reach")

    def test_dates_are_normalised_before_they_are_compared_as_text(self):
        self.assertEqual(self.panel.iso_date("2026-12-1"), "2026-12-01")
        status, body, _ = self.request("/api/search?q=roof&since=2026-12-1")
        self.assertEqual(status, 200)
        argv = json.loads((self.fx.bin / "search.argv").read_text(encoding="utf-8"))
        self.assertIn("2026-12-01", argv)
        status, body, _ = self.request("/api/search?q=roof&since=yesterday")
        self.assertEqual(status, 500)
        self.assertIn("2026-12-01", body, "the message shows the expected form")
        command, label = self.panel.job_command("rebuild", {"date": "2026-9-5"})
        self.assertEqual(command[-1], "2026-09-05")

    def test_a_key_pasted_beside_the_saved_placeholder_is_stored_without_it(self):
        placeholder = self.panel.SECRET_PLACEHOLDER
        status, body, _ = self.request("/api/config", method="POST",
                                       body={"values": {"OPENROUTER_API_KEY": placeholder + "sk-or-NEW"}})
        self.assertEqual(status, 200, body)
        self.assertEqual(pipeline_config.load(self.fx.config_path)["OPENROUTER_API_KEY"], "sk-or-NEW")
        status, body, _ = self.request("/api/config", method="POST",
                                       body={"values": {"OPENROUTER_API_KEY": placeholder}})
        self.assertEqual(pipeline_config.load(self.fx.config_path)["OPENROUTER_API_KEY"], "sk-or-NEW",
                         "the bare placeholder means unchanged")

    def test_a_value_with_a_unicode_line_separator_cannot_add_a_setting(self):
        status, body, _ = self.request("/api/config", method="POST", body={"values": {
            "SESSION_SUBJECT": "roofing\u2028PURGE_DEVICE=1\u2028X="}})
        self.assertEqual(status, 400)
        self.assertIn("line break", body)
        self.assertNotEqual(pipeline_config.load(self.fx.config_path).get("PURGE_DEVICE"), "1")

    def test_the_link_names_the_address_really_listened_on_and_a_change_is_announced(self):
        status, body, _ = self.request("/api/config", method="POST",
                                       body={"values": {"PANEL_BIND": "0.0.0.0", "PANEL_PORT": "9999"}})
        reply = json.loads(body)
        self.assertEqual(status, 200, body)
        self.assertIn("applies after the panel restarts", reply["notice"])
        status, body, _ = self.request("/api/link")
        self.assertTrue(json.loads(body)["url"].startswith(f"http://127.0.0.1:{self.port}/?token="),
                        "not the address that is only in the settings so far")
        status, body, _ = self.request("/api/config", method="POST",
                                       body={"values": {"SESSION_SUBJECT": "roofing"}})
        self.assertIn("notice", json.loads(body), "still pending until the restart")

    def test_status_reports_the_installation(self):
        self.fx.add_recording()
        self.fx.add_session()
        status, body, _ = self.request("/api/status")

        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertEqual(data["version"], "v9.9.9")
        self.assertEqual(data["counts"], {"recordings": 1, "sessions": 1, "summarized": 1})
        self.assertIsNone(data["units"]["timer"])  # no systemctl here
        self.assertFalse(data["systemd"])
        self.assertEqual(data["summaries"]["backend"], "openrouter")
        self.assertTrue(data["summaries"]["ready"])
        self.assertEqual(data["vault"], str(self.fx.vault))
        self.assertEqual([model["key"] for model in data["models"]], ["fast", "turbo", "accurate"])
        self.assertIn("detected", data)

    def test_recorder_count_is_refreshed_in_the_background(self):
        calls = []

        def slow_scan():
            calls.append(1)
            return ["a", "b", "c"]

        watch = self.panel.RecorderWatch(ttl=60)
        with mock.patch.dict(sys.modules, {"ingest": mock.Mock(find_candidates=slow_scan)}):
            first = watch.peek()  # starts the walk, answers at once
            for _ in range(100):
                if watch.peek() == 3:
                    break
                time.sleep(0.02)
            self.assertIsNone(first)
            self.assertEqual(watch.peek(), 3)
            self.assertEqual(watch.peek(), 3)
        self.assertEqual(calls, [1], "one walk within the refresh interval")

    def test_config_form_masks_secrets_and_saves_through_the_doctor(self):
        status, body, _ = self.request("/api/config")
        data = json.loads(body)
        self.assertEqual(data["values"]["OPENROUTER_API_KEY"], "********")
        self.assertEqual(data["values"]["LLM_API_KEY"], "")
        self.assertEqual(data["values"]["VAULT_DIR"], str(self.fx.vault))
        self.assertTrue(any(s["title"] == "AI summaries" for s in data["settings"]))

        status, body, _ = self.request("/api/config", "POST", {"values": {"ARCHIVE_DIR": "relative/archive"}})
        self.assertEqual(status, 400)
        self.assertTrue(any("absolute" in f for f in json.loads(body)["failures"]))
        self.assertIn(f'ARCHIVE_DIR="{self.fx.archive}"', self.fx.config_path.read_text(encoding="utf-8"))

        status, body, _ = self.request("/api/config", "POST", {"values": {
            "SESSION_SUBJECT": "property law", "OPENROUTER_API_KEY": "********",
            "SUMMARY_BACKEND": "openrouter", "NOT_A_KEY": "ignored"}})
        self.assertEqual(status, 200, body)
        text = self.fx.config_path.read_text(encoding="utf-8")
        self.assertIn('SESSION_SUBJECT="property law"', text)
        self.assertIn('OPENROUTER_API_KEY="sk-secret"', text)
        self.assertIn('SUMMARY_BACKEND="openrouter"', text)
        self.assertNotIn("NOT_A_KEY", text)
        self.assertIn("# test config", text)
        self.assertEqual(os.stat(self.fx.config_path).st_mode & 0o777, 0o600)

    def test_untouched_defaults_are_never_written_and_blank_numbers_are_refused(self):
        status, body, _ = self.request("/api/config")
        values = json.loads(body)["values"]
        self.assertEqual(values["SESSION_NOTES"], "1")       # default, absent from the file
        self.assertEqual(values["VAD_MIN_SILENCE_MS"], "1200")
        self.assertEqual(values["SESSION_BACKFILL_DAYS"], "7")

        # the page sends every field back; nothing it did not change may be written
        status, body, _ = self.request("/api/config", "POST", {"values": values})
        self.assertEqual(status, 200, body)
        text = self.fx.config_path.read_text(encoding="utf-8")
        self.assertNotIn("SESSION_NOTES", text)
        self.assertNotIn("VAD_MIN_SILENCE_MS", text)

        values["VAD_MIN_SILENCE_MS"] = ""
        status, body, _ = self.request("/api/config", "POST", {"values": values})
        self.assertEqual(status, 400)
        self.assertTrue(any("VAD_MIN_SILENCE_MS" in f for f in json.loads(body)["failures"]))

        values["VAD_MIN_SILENCE_MS"] = "1500"
        values["SESSION_NOTES"] = "0"
        status, body, _ = self.request("/api/config", "POST", {"values": values})
        self.assertEqual(status, 200, body)
        text = self.fx.config_path.read_text(encoding="utf-8")
        self.assertIn('VAD_MIN_SILENCE_MS="1500"', text)
        self.assertIn('SESSION_NOTES="0"', text)

    def test_posts_need_the_request_marker(self):
        status, body, _ = self.request("/api/config", "POST", {"values": {}}, extra={"X-Requested-With": "browser"})
        self.assertEqual(status, 403)

    def test_notes_are_readable_only_inside_the_vault_or_archive(self):
        note = self.fx.add_session()
        status, body, _ = self.request("/api/note?path=" + urllib.request.quote(str(note)))
        self.assertEqual(status, 200)
        self.assertIn("Great.", json.loads(body)["text"])
        outside = self.fx.root / "secret.md"
        outside.write_text("no", encoding="utf-8")
        status, body, _ = self.request("/api/note?path=" + urllib.request.quote(str(outside)))
        self.assertEqual(status, 403)
        script = self.fx.vault / "evil.py"
        script.write_text("print(1)", encoding="utf-8")
        status, body, _ = self.request("/api/note?path=" + urllib.request.quote(str(script)))
        self.assertEqual(status, 403)
        status, body, _ = self.request("/api/open", "POST", {"path": str(outside)})
        self.assertEqual(status, 403)

    def test_sessions_and_recordings_listings(self):
        self.fx.add_session()
        self.fx.add_recording()
        status, body, _ = self.request("/api/sessions")
        rows = json.loads(body)
        self.assertEqual(rows[0]["id"], "abc123")
        self.assertEqual(rows[0]["recordings"], 2)
        self.assertTrue(rows[0]["summarized"])
        self.assertEqual(rows[0]["summary_model"], "openrouter:m")
        self.assertTrue(rows[0]["note_exists"])
        status, body, _ = self.request("/api/recordings")
        items = json.loads(body)
        self.assertEqual(items[0]["name"], "rec1.wav")
        self.assertTrue(items[0]["complete"])
        self.assertEqual(items[0]["note_name"], "2026-09-05 0930 transcript")

    def test_a_recording_set_aside_after_failures_is_listed_as_failed_not_waiting(self):
        audio, _note = self.fx.add_recording(complete=False)
        (self.fx.queue / audio.name).symlink_to(audio)
        status, body, _ = self.request("/api/recordings")
        self.assertIsNone(json.loads(body)[0]["failed"])
        status, body, _ = self.request("/api/status")
        self.assertEqual(json.loads(body)["queued"], 1)

        (self.fx.archive / f"{audio.name}.failed.json").write_text(json.dumps({
            "attempts": 3, "error": "InvalidDataError: bad file",
            "at": datetime.now().isoformat(timespec="seconds")}), encoding="utf-8")

        status, body, _ = self.request("/api/recordings")
        item = json.loads(body)[0]
        self.assertFalse(item["complete"])
        self.assertEqual(item["failed"], "InvalidDataError: bad file")
        status, body, _ = self.request("/api/status")
        self.assertEqual(json.loads(body)["queued"], 0, "set aside is not waiting")

    def audio_fixture(self):
        """A finished recording with a transcript note and a session note naming it."""
        audio, note = self.fx.add_recording()
        audio.write_bytes(bytes(range(256)) * 40)
        note.write_text(f"---\ntype: transcript\naudio: {audio}\n---\n\n**[0:00:05]** Hello.\n",
                        encoding="utf-8")
        session = self.fx.vault / "2026-09-05 0930 session.md"
        session.write_text("---\ntype: session\n---\n\n### 09:30 - 2026-09-05 0930 transcript\n\n"
                           "**[0:00:05]** Hello.\n", encoding="utf-8")
        with closing(sqlite3.connect(self.fx.state)) as con:
            con.execute("INSERT INTO sessions VALUES (?,?,?,?,?,?,?)",
                        ("s1", "2026-09-05T09:30:00", "2026-09-05T09:31:00", json.dumps(["d1", "gone"]),
                         str(session), 0, "2026-09-05T09:32:00"))
            con.commit()
        return audio, note, session

    def get_note(self, path):
        status, body, _ = self.request("/api/note?path=" + urllib.parse.quote(str(path)))
        self.assertEqual(status, 200, body)
        return json.loads(body)

    def test_a_note_says_which_recording_its_lines_can_play(self):
        audio, note, session = self.audio_fixture()
        self.assertEqual(self.get_note(note)["audio"], str(audio))
        reply = self.get_note(session)
        self.assertIsNone(reply["audio"])
        self.assertEqual(reply["sections"], [
            {"title": "2026-09-05 0930 transcript", "audio": str(audio)},
            {"title": "", "audio": None}], "one entry per recording of the session, in order")

    def test_a_connection_that_sends_nothing_is_dropped(self):
        import socket
        self.assertEqual(self.panel.Handler.timeout, 30)
        with mock.patch.object(self.panel.Handler, "timeout", 0.3):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as idle:
                started = time.monotonic()
                self.assertEqual(idle.recv(1), b"", "the server hangs up; it does not wait for ever")
                self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(self.request("/health", token=False)[0], 200)

    def test_a_player_that_stops_reading_ends_the_stream_quietly(self):
        audio, _note, _session = self.audio_fixture()

        class Stalled:
            def write(self, _chunk):
                raise TimeoutError("timed out")

        handler = self.panel.Handler.__new__(self.panel.Handler)
        handler.headers = {}
        handler.wfile = Stalled()
        handler.close_connection = False
        with mock.patch.object(handler, "send_response"), mock.patch.object(handler, "send_header"), \
                mock.patch.object(handler, "end_headers"):
            self.assertIsNone(handler.send_audio(audio))
        self.assertTrue(handler.close_connection, "half a file was sent: this connection cannot be reused")

    def test_the_page_builds_play_links_without_pattern_surprises(self):
        page = (ROOT / "panel" / "index.html").read_text(encoding="utf-8")
        self.assertIn('.replace(stamp, () => `<a class="ts"', page,
                      'a replacement string would read "$&" and "$$" in a file name as patterns')
        self.assertIn("delete player.dataset.audio;", page,
                      "after a failed load the next click must load the recording again")

    def test_a_note_renamed_in_the_notes_app_is_not_offered_as_a_link(self):
        _audio, note = self.fx.add_recording()
        self.assertEqual(json.loads(self.request("/api/recordings")[1])[0]["note"], str(note))
        note.rename(note.with_name("Call with the roofer.md"))
        item = json.loads(self.request("/api/recordings")[1])[0]
        self.assertEqual((item["note"], item["note_name"], item["note_missing"], item["complete"]),
                         (None, None, True, True))
        status, body, _ = self.request("/api/note?path=" + urllib.parse.quote(str(note)))
        self.assertEqual(status, 404)
        self.assertIn("renamed or deleted", json.loads(body)["error"])
        status, body, _ = self.request("/api/note?path=/etc/passwd")
        self.assertEqual(status, 403, "a path outside the notes folder is still simply refused")
        status, _body, _ = self.request("/api/note?path=" + urllib.parse.quote(str(self.fx.vault / "x.txt")))
        self.assertEqual(status, 403)

    def test_a_folder_that_cannot_be_used_is_refused_on_save(self):
        blocker = self.fx.root / "a-file"
        blocker.write_text("x", encoding="utf-8")
        before = self.fx.config_path.read_text(encoding="utf-8")
        for key in ("VAULT_DIR", "ARCHIVE_DIR", "QUEUE_DIR", "STATE_DB"):
            status, body, _ = self.request("/api/config", "POST", {"values": {key: str(blocker / "sub" / "x")}})
            self.assertEqual(status, 400, key)
            self.assertIn(key, " ".join(json.loads(body)["failures"]))
        self.assertEqual(self.fx.config_path.read_text(encoding="utf-8"), before)
        fine = self.fx.root / "new" / "notes"
        status, _body, _ = self.request("/api/config", "POST", {"values": {"VAULT_DIR": str(fine)}})
        self.assertEqual(status, 200, "a folder that does not exist yet but can be made is fine")
        # A folder that was already unusable does not block saving something else.
        self.fx.config_path.write_text(before.replace(str(self.fx.vault), str(blocker / "v")), encoding="utf-8")
        status, _body, _ = self.request("/api/config", "POST", {"values": {"SESSION_SUBJECT": "roofing"}})
        self.assertEqual(status, 200)

    def test_a_single_custom_model_is_named_on_home(self):
        self.assertEqual(json.loads(self.request("/api/status")[1])["profile"], "fast")
        text = self.fx.config_path.read_text(encoding="utf-8")
        self.fx.config_path.write_text(
            text.replace('WHISPER_MODEL_PROFILE="fast"', 'WHISPER_MODEL_PROFILE=""') + 'WHISPER_MODEL="tiny"\n',
            encoding="utf-8")
        self.assertEqual(json.loads(self.request("/api/status")[1])["profile"], "custom (tiny)")

    def followup_note(self):
        """A session note with follow-ups in its summary and a look-alike line in its transcript."""
        note = self.fx.add_session()
        note.write_text(
            "---\ndate: 2026-09-05\nsummary_model: m\n---\n\n# Session\n\n## Summary\n\n## Follow-ups\n"
            "- [ ] Dale: send the **written** estimate\n- [x] Take photos\n* [ ] Call the insurer\n\n"
            "My own task:\n- [ ] Buy sealant\n\n## Recordings\n\n- one\n\n---\n\n## Combined transcript\n\n"
            "- [ ] said aloud, not a task\n", encoding="utf-8")
        return note

    def test_follow_ups_are_every_checkbox_above_the_transcript(self):
        note = self.followup_note()
        items = json.loads(self.request("/api/followups")[1])
        self.assertEqual([(item["text"], item["done"]) for item in items],
                         [("Dale: send the **written** estimate", False), ("Take photos", True),
                          ("Call the insurer", False), ("Buy sealant", False)])
        self.assertEqual({item["note"] for item in items}, {str(note)})
        self.assertEqual(items[0]["started_at"], "2026-09-05T09:00:00")
        self.assertIsNone(items[0]["title"], "this database was made before sessions had titles")

    def test_ticking_a_follow_up_changes_that_line_of_the_note_and_no_other(self):
        note = self.followup_note()
        before = note.read_text(encoding="utf-8")
        item = json.loads(self.request("/api/followups")[1])[2]
        body = {"note": item["note"], "line": item["line"], "text": item["text"], "done": True}
        status, reply, _ = self.request("/api/followup", "POST", body)
        self.assertEqual((status, json.loads(reply)["done"]), (200, True))
        self.assertEqual(note.read_text(encoding="utf-8"), before.replace("* [ ] Call the insurer", "* [x] Call the insurer"))
        # The note was edited in the notes app meanwhile: lines moved down by two.
        note.write_text(note.read_text(encoding="utf-8").replace("## Follow-ups\n", "## Follow-ups\n\nA remark.\n"),
                        encoding="utf-8")
        status, _reply, _ = self.request("/api/followup", "POST", {**body, "done": False})
        self.assertEqual(status, 200, "found again by its text")
        self.assertIn("* [ ] Call the insurer", note.read_text(encoding="utf-8"))
        self.assertEqual(oct(note.stat().st_mode & 0o777), oct(0o644), "the note keeps its permissions")

    def test_a_follow_up_that_is_no_longer_there_changes_nothing(self):
        note = self.followup_note()
        before = note.read_text(encoding="utf-8")
        for body in ({"note": str(note), "line": 9, "text": "Not in the note", "done": True},
                     {"note": str(note), "line": 99, "text": "said aloud, not a task", "done": True},
                     {"note": str(note), "line": 25, "text": "said aloud, not a task", "done": True},
                     {"note": "/etc/passwd", "line": 0, "text": "x", "done": True},
                     {"note": str(self.fx.vault / "stranger.md"), "line": 0, "text": "x", "done": True}):
            if body["note"].endswith("stranger.md"):
                Path(body["note"]).write_text("- [ ] x\n", encoding="utf-8")
            status, reply, _ = self.request("/api/followup", "POST", body)
            self.assertEqual(status, 400, reply)
        self.assertEqual(note.read_text(encoding="utf-8"), before)
        self.assertEqual(self.request("/api/followup", "POST", {}, token=False)[0], 401)

    def test_sessions_carry_their_titles_once_the_database_has_them(self):
        self.fx.add_session()
        self.assertIsNone(json.loads(self.request("/api/sessions")[1])[0]["title"])
        with closing(sqlite3.connect(self.fx.state)) as con:
            con.execute("ALTER TABLE sessions ADD COLUMN title TEXT")
            con.execute("UPDATE sessions SET title='Roof estimate with Dale'")
            con.commit()
        self.assertEqual(json.loads(self.request("/api/sessions")[1])[0]["title"], "Roof estimate with Dale")
        self.assertEqual(json.loads(self.request("/api/followups")[1]), [])

    def test_the_status_lists_the_kinds_of_summary_and_how_notes_open(self):
        status = json.loads(self.request("/api/status")[1])
        names = [kind["name"] for kind in status["templates"]]
        self.assertEqual(names[0], "general")
        self.assertIn({"name": "phone-call", "label": "Phone call"}, status["templates"])
        self.assertEqual(status["template"], "general")
        self.assertEqual(status["notes_open_in"], "editor", "this notes folder is not in an Obsidian vault")
        (self.fx.vault / ".obsidian").mkdir()
        with mock.patch.object(self.panel.notify, "obsidian_installed", return_value=True):
            self.assertEqual(json.loads(self.request("/api/status")[1])["notes_open_in"], "obsidian")
            with mock.patch.object(self.panel.shutil, "which", return_value="/usr/bin/xdg-open"), \
                    mock.patch.object(self.panel.subprocess, "Popen") as popen:
                note = self.fx.add_session()
                self.assertEqual(self.request("/api/open", "POST", {"path": str(note)})[0], 200)
            self.assertTrue(popen.call_args.args[0][1].startswith("obsidian://open?path="))

    def test_rename_and_summarize_as_become_plain_commands(self):
        command = self.panel.job_command
        python, script = self.panel.PYTHON, str(self.fx.bin / "sessions.py")
        self.assertEqual(command("rename", {"id": "abc123", "title": "  Roof   estimate "}),
                         ([python, script, "title", "--id", "abc123", "--set", "Roof estimate"], "Rename a session"))
        for bad in ({"id": "abc123", "title": " "}, {"id": "", "title": "x"}, {"id": "a", "title": "x" * 121}):
            with self.assertRaises(ValueError):
                command("rename", bad)
        self.assertEqual(command("summarize", {"ids": ["abc123"], "template": "Phone-Call"})[0],
                         [python, script, "summarize", "--id", "abc123", "--template", "phone-call"])
        self.assertEqual(command("retry", {"template": "", "backend": ""})[0], [python, script, "retry"])
        with self.assertRaises(ValueError):
            command("summarize", {"ids": ["abc123"], "template": "../../etc/passwd"})

    def test_a_stale_audio_line_falls_back_to_the_completion_marker(self):
        audio, note, _session = self.audio_fixture()
        note.write_text("---\ntype: transcript\naudio: /old/place/rec1.wav\n---\n", encoding="utf-8")
        self.assertEqual(self.get_note(note)["audio"], str(audio))
        note.write_text("---\ntype: transcript\naudio: /etc/passwd\n---\n", encoding="utf-8")
        self.assertEqual(self.get_note(note)["audio"], str(audio), "never a path outside the archive")

    def test_audio_is_served_whole_and_in_ranges_for_seeking(self):
        audio, _note, _session = self.audio_fixture()
        data = audio.read_bytes()
        url = "/api/audio?path=" + urllib.parse.quote(str(audio))
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{url}",
                                     headers={"X-Panel-Token": self.token})
        with urllib.request.urlopen(req, timeout=10) as reply:
            self.assertEqual((reply.status, reply.headers["Content-Type"], reply.headers["Accept-Ranges"]),
                             (200, "audio/wav", "bytes"))
            self.assertEqual(reply.read(), data)
        for header, expected, content_range in (
                ("bytes=100-199", data[100:200], f"bytes 100-199/{len(data)}"),
                ("bytes=10000-", data[10000:], f"bytes 10000-{len(data) - 1}/{len(data)}"),
                ("bytes=-50", data[-50:], f"bytes {len(data) - 50}-{len(data) - 1}/{len(data)}")):
            req = urllib.request.Request(f"http://127.0.0.1:{self.port}{url}",
                                         headers={"X-Panel-Token": self.token, "Range": header})
            with urllib.request.urlopen(req, timeout=10) as reply:
                self.assertEqual(reply.status, 206, header)
                self.assertEqual(reply.headers["Content-Range"], content_range)
                self.assertEqual(reply.read(), expected, header)
        status, _body, headers = self.request(url, extra={"Range": f"bytes={len(data) + 5}-"})
        self.assertEqual((status, headers["Content-Range"]), (416, f"bytes */{len(data)}"))

    def test_only_archived_recordings_can_be_fetched_as_audio(self):
        audio, note, _session = self.audio_fixture()
        outside = self.fx.root / "elsewhere.wav"
        outside.write_bytes(b"x" * 100)
        sneaky = self.fx.archive / "link.wav"
        sneaky.symlink_to(self.fx.config_path)
        for path in (self.fx.config_path, note, outside, sneaky, self.fx.archive,
                     f"{self.fx.archive}/../config.env", self.fx.archive / "missing.wav",
                     self.fx.archive / f"{audio.name}.json"):
            status, _body, _ = self.request("/api/audio?path=" + urllib.parse.quote(str(path)))
            self.assertEqual(status, 403, str(path))
        status, _body, _ = self.request("/api/audio?path=" + urllib.parse.quote(str(audio)), token=False)
        self.assertEqual(status, 401)

    def test_the_archive_is_measured_by_its_audio(self):
        audio, _note, _session = self.audio_fixture()
        (self.fx.archive / "old.opus").write_bytes(b"o" * 2048)
        usage = self.panel.archive_usage(pipeline_config.load(self.fx.config_path))
        self.assertEqual((usage["files"], usage["compressed"]), (2, 1), "sidecars are not recordings")
        self.assertEqual(usage["bytes"], audio.stat().st_size + 2048)
        self.assertEqual(usage["size"], "12.0 KiB")
        command, label = self.panel.job_command("compress", {})
        self.assertEqual(command[-2:], [str(self.fx.bin / "housekeeping.py"), "--now"])
        status, body, _ = self.request("/api/status")
        self.assertIn("archive", json.loads(body))

    def test_search_uses_the_search_script(self):
        status, body, _ = self.request("/api/search?q=roof+leak&since=2026-09-01")
        self.assertEqual(status, 200)
        hits = json.loads(body)
        self.assertEqual(hits[0]["speaker"], "Speaker 1")
        self.assertEqual(json.loads((self.fx.bin / "search.argv").read_text()),
                         ["--json", "--limit", "100", "--since", "2026-09-01", "--", "roof", "leak"])
        status, body, _ = self.request("/api/search?q=")
        self.assertEqual(json.loads(body), [])

    def test_jobs_run_the_matching_script(self):
        status, body, _ = self.request("/api/jobs", "POST",
                                       {"kind": "summarize", "params": {"ids": ["abc123", "def"], "backend": "command"}})
        self.assertEqual(status, 202, body)
        jobs = self.wait_jobs()
        self.assertEqual(jobs[0]["status"], "done")
        self.assertIn("fake ran", jobs[0]["output"])
        self.assertEqual(json.loads((self.fx.bin / "sessions.argv").read_text()),
                         ["summarize", "--id", "abc123", "--id", "def", "--backend", "command"])

        status, body, _ = self.request("/api/jobs", "POST", {"kind": "model-cache", "params": {"action": "status", "profile": "fast"}})
        self.assertEqual(status, 202)
        self.wait_jobs()
        self.assertEqual(json.loads((self.fx.bin / "model-cache.argv").read_text()), ["status", "fast"])

        status, body, _ = self.request("/api/jobs", "POST", {"kind": "launch-missiles", "params": {}})
        self.assertEqual(status, 400)
        status, body, _ = self.request("/api/jobs", "POST", {"kind": "summarize", "params": {"ids": []}})
        self.assertEqual(status, 400)
        status, body, _ = self.request("/api/jobs", "POST", {"kind": "timer", "params": {"action": "pause"}})
        self.assertEqual(status, 400)  # no systemd in the test environment
        status, body, _ = self.request("/api/jobs", "POST", {"kind": "rebuild", "params": {"date": "yesterday"}})
        self.assertEqual(status, 400)

    def test_job_output_streams_while_the_job_runs(self):
        (self.fx.bin / "doctor.py").write_text(
            "import sys, time\nprint('OK  first line', flush=True)\ntime.sleep(1.5)\n"
            "print('FAIL last line', flush=True)\nsys.exit(1)\n", encoding="utf-8")
        status, body, _ = self.request("/api/jobs", "POST", {"kind": "doctor", "params": {}})
        self.assertEqual(status, 202, body)
        for _ in range(100):
            jobs = json.loads(self.request("/api/jobs")[1])
            if "first line" in jobs[0]["output"]:
                break
            time.sleep(0.05)
        self.assertEqual(jobs[0]["status"], "running", "the first line shows before the job ends")
        self.assertNotIn("last line", jobs[0]["output"])
        jobs = self.wait_jobs()
        self.assertEqual(jobs[0]["status"], "failed")
        self.assertEqual(jobs[0]["returncode"], 1)
        self.assertIn("FAIL last line", jobs[0]["output"])

    def test_log_and_vaults_endpoints(self):
        (self.fx.root / "pipeline.log").write_text("one\ntwo\nthree\n", encoding="utf-8")
        status, body, _ = self.request("/api/log?lines=2")
        self.assertEqual(json.loads(body)["text"], "two\nthree")
        with mock.patch.object(self.panel.setup_module, "find_vaults", return_value=[Path("/home/me/Notes")]):
            status, body, _ = self.request("/api/vaults")
        self.assertEqual(json.loads(body), ["/home/me/Notes"])


class ByteRangeTests(unittest.TestCase):
    def test_ranges_a_player_sends(self):
        byte_range = load_panel().byte_range
        self.assertIsNone(byte_range(None, 1000))
        self.assertEqual(byte_range("bytes=0-", 1000), (0, 999))
        self.assertEqual(byte_range("bytes=200-299", 1000), (200, 299))
        self.assertEqual(byte_range("bytes=900-5000", 1000), (900, 999), "clipped to the file")
        self.assertEqual(byte_range("bytes=-100", 1000), (900, 999))
        self.assertEqual(byte_range("bytes=-5000", 1000), (0, 999))
        self.assertIs(byte_range("bytes=1000-", 1000), False)
        self.assertIs(byte_range("bytes=500-400", 1000), False)
        self.assertIs(byte_range("bytes=-0", 1000), False)
        for odd in ("bytes=a-b", "items=0-5", "bytes=0-5,10-15", "bytes=5"):
            self.assertIsNone(byte_range(odd, 1000), odd)


class HelperTests(unittest.TestCase):
    def test_job_commands_are_exactly_what_a_person_would_type(self):
        panel = load_panel()
        with mock.patch.object(panel, "BIN", Path("/app/bin")), \
                mock.patch.object(panel, "PYTHON", "/app/venv/bin/python"), \
                mock.patch.object(panel.shutil, "which", return_value="/usr/bin/systemctl"):
            command, label = panel.job_command("cycle", {})
            self.assertEqual(command, ["systemctl", "--user", "start", "usb-audio-transcriber.service"])
            command, label = panel.job_command("timer", {"action": "resume"})
            self.assertEqual(command[:3], ["systemctl", "--user", "start"])
            command, label = panel.job_command("index", {})
            self.assertEqual(command, ["/app/venv/bin/python", "/app/bin/search.py", "--index"])
            command, label = panel.job_command("test-backend", {"backend": "openai"})
            self.assertEqual(command[-2:], ["--backend", "openai"])
            command, label = panel.job_command("retry-failed", {})
            self.assertEqual(command, ["/app/venv/bin/python", "/app/bin/transcribe.py",
                                       "--forget-failures"])
        with mock.patch.object(panel.shutil, "which", return_value=None):
            command, label = panel.job_command("cycle", {})
            self.assertEqual(command[0], "bash")
            with self.assertRaises(ValueError):
                panel.job_command("summarize", {"backend": "telepathy", "ids": ["a"]})

    def test_the_panel_opens_as_its_own_window_where_a_browser_allows_it(self):
        panel = load_panel()
        url = "http://127.0.0.1:8765/?token=abc"
        with mock.patch.object(panel.shutil, "which",
                               side_effect=lambda name: "/usr/bin/brave-browser" if name == "brave-browser" else None):
            command = panel.app_window_command(url)
        self.assertEqual(command[:2], ["/usr/bin/brave-browser", f"--app={url}"])
        with mock.patch.object(panel.shutil, "which", return_value=None):
            self.assertIsNone(panel.app_window_command(url), "no such browser: fall back to a tab")

    def test_jobs_run_with_the_installations_python_not_the_one_that_typed_the_command(self):
        panel = load_panel()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            venv = root / "venv" / "bin" / "python"
            venv.parent.mkdir(parents=True)
            with mock.patch.object(panel, "ROOT", root), mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("USB_AUDIO_TRANSCRIBER_PYTHON", None)
                self.assertEqual(panel.pipeline_python(), sys.executable, "no venv: pipx, or a checkout")
                venv.write_text("#!/bin/sh\n", encoding="utf-8")
                venv.chmod(0o755)
                self.assertEqual(panel.pipeline_python(), str(venv))
                other = root / "pipx-python"
                other.write_text("#!/bin/sh\n", encoding="utf-8")
                other.chmod(0o755)
                with mock.patch.dict(os.environ, {"USB_AUDIO_TRANSCRIBER_PYTHON": str(other)}):
                    self.assertEqual(panel.pipeline_python(), str(other))
                with mock.patch.dict(os.environ, {"USB_AUDIO_TRANSCRIBER_PYTHON": str(root / "gone")}):
                    self.assertEqual(panel.pipeline_python(), str(venv))

    def test_a_port_that_is_taken_is_said_in_one_line(self):
        import io
        import socket
        panel = load_panel()
        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen(1)
            port = busy.getsockname()[1]
            errors = io.StringIO()
            with mock.patch.object(panel, "bind_settings", return_value=("127.0.0.1", port)), \
                    mock.patch.object(panel, "TOKEN_FILE", Path(tempfile.gettempdir()) / "unused-token"), \
                    mock.patch("sys.stderr", errors):
                self.assertEqual(panel.serve([]), 1)
        self.assertIn(f"Port {port}", errors.getvalue())
        self.assertIn("PANEL_PORT", errors.getvalue())
        self.assertNotIn("Traceback", errors.getvalue())

    def test_private_link_carries_the_token(self):
        panel = load_panel()
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(panel, "TOKEN_FILE", Path(directory) / "token"), \
                    mock.patch.object(panel, "load", return_value={"PANEL_BIND": "127.0.0.1", "PANEL_PORT": "9000"}):
                url = panel.panel_url()
                self.assertTrue(url.startswith("http://127.0.0.1:9000/?token="))
                self.assertEqual(url, panel.panel_url(), "the token must be stable")


if __name__ == "__main__":
    unittest.main()
