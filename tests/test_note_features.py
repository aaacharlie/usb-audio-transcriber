"""Titles, tickable follow-ups, summary templates, and opening notes in Obsidian."""
import importlib.util
import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))
sys.path.insert(0, str(ROOT / "tests"))
import llm  # noqa: E402
import notify  # noqa: E402
from test_resilience import load_script  # noqa: E402
from test_sessions import Fixture, at, load_sessions  # noqa: E402

SUMMARY = """**Title:** "Roof estimate with Dale."

## Executive summary
The roof needs work.

## Decisions
- Repair now.

## Follow-ups
- Dale: send the written estimate by Friday
* Call the insurer
- [x] Take photos

## Open questions
- Who pays?
"""


class SummaryTextTests(unittest.TestCase):
    def test_a_title_line_is_taken_off_the_summary(self):
        title, rest = llm.split_title(SUMMARY)
        self.assertEqual(title, "Roof estimate with Dale")
        self.assertTrue(rest.startswith("## Executive summary"))
        for line in ("Title: Plain", "# Title: Heading", "title:  spaced  out ", "**Title**: Bold key"):
            self.assertIsNotNone(llm.split_title(line + "\n\nBody")[0], line)
        self.assertEqual(llm.split_title("\n\nTitle: After blank lines\nBody"), ("After blank lines", "Body"))

    def test_a_summary_without_a_title_is_left_whole(self):
        text = "## Executive summary\nTitle: not at the top\n"
        self.assertEqual(llm.split_title(text), (None, text))
        self.assertEqual(llm.split_title(""), (None, ""))
        self.assertEqual(llm.split_title("Title:   \nBody")[0], None)

    def test_a_long_title_is_cut_at_a_word(self):
        title, _ = llm.split_title("Title: " + "word " * 60)
        self.assertLessEqual(len(title), 95)
        self.assertTrue(title.endswith("word..."))

    def test_follow_ups_become_checkboxes_and_nothing_else_does(self):
        _title, body = llm.split_title(SUMMARY)
        done = llm.checkboxes(body)
        self.assertIn("- [ ] Dale: send the written estimate by Friday", done)
        self.assertIn("- [ ] Call the insurer", done)
        self.assertIn("- [x] Take photos", done, "one already ticked stays as it is")
        self.assertIn("\n- Repair now.", done, "a decision is not a task")
        self.assertIn("\n- Who pays?", done)
        none = llm.checkboxes("## Follow-ups\n- None identified\n")
        self.assertNotIn("[ ]", none)
        for heading in ("## Action items", "### Next steps", "## To-dos", "## Follow ups"):
            self.assertIn("- [ ] x", llm.checkboxes(f"{heading}\n- x\n"), heading)

    def test_the_templates_that_ship_are_found_and_yours_beside_the_settings_too(self):
        names = set(llm.summary_templates())
        self.assertLessEqual({"general", "meeting", "phone-call", "site-visit", "voice-memo", "lecture"}, names)
        with tempfile.TemporaryDirectory() as directory:
            mine = Path(directory) / "prompts" / "templates"
            mine.mkdir(parents=True)
            (mine / "board-meeting.md").write_text("About {subject}.", encoding="utf-8")
            (mine / "Not A Name!.md").write_text("x", encoding="utf-8")
            (mine / "general.md").write_text("x", encoding="utf-8")
            with mock.patch.object(llm, "ROOT", Path(directory)):
                found = llm.summary_templates()
            self.assertEqual(found["board-meeting"], mine / "board-meeting.md")
            self.assertNotIn("not a name!", found)
            self.assertEqual(found["general"], ROOT / "prompts" / "session-summary.md",
                             "the general prompt is the bundled one (or SESSION_PROMPT_FILE)")
        self.assertEqual(llm.template_label("phone-call"), "Phone call")

    def test_every_bundled_prompt_has_the_subject_and_a_follow_up_checklist(self):
        for name, path in llm.summary_templates().items():
            text = path.read_text(encoding="utf-8")
            self.assertIn("{subject}", text, name)
            self.assertIn("## Follow-ups", text, name)
            self.assertIn('"- [ ] "', text, name)


class SessionTitleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fixture = Fixture(Path(self.tmp.name), SUMMARY_BACKEND="openrouter", OPENROUTER_API_KEY="k")
        self.fixture.recording(at(9, 30), 30)
        self.module = load_sessions(self.fixture.config)
        lock = mock.patch.object(self.module, "LOCK_FILE", Path(self.tmp.name) / "sessions.lock")
        lock.start()
        self.addCleanup(lock.stop)

    def row(self):
        with closing(sqlite3.connect(self.fixture.state)) as con:
            return con.execute("SELECT id, title, title_manual FROM sessions").fetchone()

    def main(self, *argv, reply=SUMMARY):
        with mock.patch.object(self.module, "call_llm", return_value=reply) as model, \
                mock.patch.object(self.module.notify, "send"):
            code = self.module.main(list(argv))
        return code, model

    def test_a_new_session_note_carries_the_models_title(self):
        with mock.patch.object(self.module, "call_llm", return_value=SUMMARY) as model:
            note = self.fixture.run(self.module)[0]
        self.assertIn('starts with "Title: "', model.call_args.args[0], "every prompt asks for one")
        text = note.read_text(encoding="utf-8")
        self.assertIn('\ntitle: "Roof estimate with Dale"\n', text)
        self.assertIn('\naliases: ["Roof estimate with Dale"]\n', text)
        self.assertIn("\n# Roof estimate with Dale\n\n*Saturday, September 05 2026, 09:00 to 09:30*\n", text)
        self.assertNotIn("Title:", text.split("## Summary")[1])
        self.assertIn("- [ ] Call the insurer", text)
        self.assertEqual(self.row()[1:], ("Roof estimate with Dale", 0))
        self.assertEqual(self.fixture.notifications[0].args[:2], ("Session note ready", "Roof estimate with Dale"))
        self.assertEqual(note.name, "2026-09-05 0900 session.md", "the file keeps its name, so links keep working")

    def test_a_note_without_a_summary_keeps_its_dated_heading_until_it_gets_one(self):
        with mock.patch.object(self.module, "call_llm", side_effect=OSError("offline")):
            note = self.fixture.run(self.module)[0]
        before = note.read_text(encoding="utf-8")
        self.assertIn("# Session - Saturday, September 05 2026, 09:00 to 09:30", before)
        self.assertNotIn("title:", before)
        note.write_text(before + "\nMy own footer.\n", encoding="utf-8")
        self.assertEqual(self.main("retry")[0], 0)
        text = note.read_text(encoding="utf-8")
        self.assertIn("\n# Roof estimate with Dale\n\n*Saturday, September 05 2026, 09:00 to 09:30*\n", text)
        self.assertIn('title: "Roof estimate with Dale"', text)
        self.assertIn("My own footer.", text)

    def test_the_automatic_retry_titles_the_note_too(self):
        with mock.patch.object(self.module, "call_llm", side_effect=OSError("offline")):
            note = self.fixture.run(self.module)[0]
        with closing(sqlite3.connect(self.fixture.state)) as con:
            con.execute("UPDATE sessions SET summary_tried_at='2026-01-01T00:00:00'")
            con.commit()
        with mock.patch.object(self.module, "call_llm", return_value=SUMMARY):
            self.fixture.run(self.module, "retry_due")
        text = note.read_text(encoding="utf-8")
        self.assertIn("# Roof estimate with Dale", text)
        self.assertNotIn("Title:", text)
        self.assertEqual(self.row()[1], "Roof estimate with Dale")

    def test_a_title_you_typed_survives_later_summaries(self):
        with mock.patch.object(self.module, "call_llm", return_value=SUMMARY):
            note = self.fixture.run(self.module)[0]
        ident = self.row()[0]
        self.assertEqual(self.main("title", "--id", ident, "--set", '  Dale\'s "roof"  quote ')[0], 0)
        text = note.read_text(encoding="utf-8")
        self.assertIn("\n# Dale's \"roof\" quote\n", text)
        self.assertIn(f"title: {json.dumps(chr(68) + chr(97) + 'le' + chr(39) + 's ' + chr(34) + 'roof' + chr(34) + ' quote')}", text)
        self.assertNotIn("Roof estimate with Dale", text.split("## Summary")[0])
        self.assertEqual(self.row()[1:], ("Dale's \"roof\" quote", 1))
        again = SUMMARY.replace("Roof estimate with Dale.", "Something the model prefers.")
        self.assertEqual(self.main("summarize", "--id", ident, reply=again)[0], 0)
        self.assertIn("\n# Dale's \"roof\" quote\n", note.read_text(encoding="utf-8"))
        self.assertEqual(self.row()[1:], ("Dale's \"roof\" quote", 1))

    def test_a_heading_or_alias_list_you_wrote_is_left_alone(self):
        lines = ["---", "date: 2026-09-05", 'title: "Old"', "aliases: [roof, dale]", "---", "",
                 "# My own heading", "", "## Summary", ""]
        self.module.set_title(lines, "New")
        self.assertEqual(lines[2:4], ['title: "New"', "aliases: [roof, dale]"])
        self.assertIn("# My own heading", lines)
        ours = ["---", 'title: "Old"', 'aliases: ["Old"]', "---", "", "# Old", "", "## Summary"]
        self.module.set_title(ours, "New")
        self.assertEqual(ours[1:3] + [ours[5]], ['title: "New"', 'aliases: ["New"]', "# New"])
        plain = ["# No front matter"]
        self.module.set_title(plain, "New")
        self.assertEqual(plain, ["# No front matter"])

    def test_rename_needs_a_session_and_a_title(self):
        with mock.patch.object(self.module, "call_llm", return_value=SUMMARY):
            self.fixture.run(self.module)
        for argv in (("title",), ("title", "--id", self.row()[0]), ("title", "--id", self.row()[0], "--set", "  ")):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr"):
                self.main(*argv)
        self.assertEqual(self.main("title", "--id", "no-such", "--set", "x")[0], 1)

    def test_a_summary_can_be_laid_out_for_a_kind_of_recording(self):
        with mock.patch.object(self.module, "call_llm", return_value=SUMMARY):
            self.fixture.run(self.module)
        ident = self.row()[0]
        _code, model = self.main("summarize", "--id", ident, "--template", "phone-call")
        self.assertIn("This session is a phone call", model.call_args.args[0])
        _code, model = self.main("summarize", "--id", ident)
        self.assertIn("summarize the session completely", model.call_args.args[0], "back to the usual one")
        with self.assertRaises(SystemExit), mock.patch("sys.stderr") as said:
            self.main("summarize", "--id", ident, "--template", "no-such-kind")
        self.assertIn("phone-call", "".join(str(call) for call in said.write.call_args_list))

    def test_the_configured_kind_is_the_usual_one(self):
        fixture = Fixture(Path(tempfile.mkdtemp(dir=self.tmp.name)), SUMMARY_BACKEND="openrouter",
                          OPENROUTER_API_KEY="k", SESSION_TEMPLATE="Voice-Memo")
        fixture.recording(at(9, 30), 30)
        module = load_sessions(fixture.config)
        with mock.patch.object(module, "call_llm", return_value=SUMMARY) as model:
            fixture.run(module)
        self.assertIn("This session is a voice memo", model.call_args.args[0])
        self.assertEqual(module.prompt_file(), ROOT / "prompts" / "templates" / "voice-memo.md")

    def test_the_doctor_refuses_a_kind_that_does_not_exist(self):
        doctor = load_script("doctor", {})
        base = {"ARCHIVE_DIR": "/a", "QUEUE_DIR": "/q", "STATE_DB": "/s/db", "VAULT_DIR": "/v", "AUDIO_EXTS": "wav"}
        self.assertEqual(doctor.check_config({**base, "SESSION_TEMPLATE": "phone-call"}), [])
        self.assertEqual(doctor.check_config({**base, "SESSION_TEMPLATE": ""}), [])
        self.assertTrue(any("SESSION_TEMPLATE" in f for f in doctor.check_config({**base, "SESSION_TEMPLATE": "nope"})))


class OpenInObsidianTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.vault = Path(self.tmp.name).resolve() / "My Vault"
        (self.vault / ".obsidian").mkdir(parents=True)
        self.note = self.vault / "Transcripts" / "2026-09-05 0900 session.md"
        self.note.parent.mkdir()
        self.note.write_text("x", encoding="utf-8")

    def test_a_note_in_a_vault_opens_in_obsidian_when_it_is_installed(self):
        with mock.patch.object(notify, "obsidian_installed", return_value=True):
            target = notify.open_target(self.note)
            self.assertEqual(target, "obsidian://open?path=" + notify.quote(str(self.note), safe=""))
            self.assertNotIn(" ", target)
            self.assertNotIn("/", target.split("path=")[1], "the whole path is one encoded value")
            self.assertEqual(notify.open_target(self.note.parent), str(self.note.parent), "a folder: file manager")
            self.assertEqual(notify.open_target(self.vault / "audio.wav"), str(self.vault / "audio.wav"))
        self.assertEqual(notify.obsidian_vault(self.note), self.vault)

    def test_without_obsidian_or_outside_a_vault_it_opens_as_before(self):
        with mock.patch.object(notify, "obsidian_installed", return_value=False):
            self.assertEqual(notify.open_target(self.note), str(self.note))
        outside = Path(self.tmp.name) / "plain.md"
        outside.write_text("x", encoding="utf-8")
        with mock.patch.object(notify, "obsidian_installed", return_value=True):
            self.assertEqual(notify.open_target(outside), str(outside))
        self.assertIsNone(notify.obsidian_vault(outside))

    def test_whether_obsidian_is_installed_is_asked_of_the_desktop_once(self):
        with mock.patch.object(notify, "_OBSIDIAN_INSTALLED", None), \
                mock.patch.object(notify.subprocess, "run") as run:
            run.return_value.stdout = "obsidian.desktop\n"
            self.assertTrue(notify.obsidian_installed())
            self.assertTrue(notify.obsidian_installed())
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[0][:3], ["xdg-mime", "query", "default"])
        with mock.patch.object(notify, "_OBSIDIAN_INSTALLED", None), \
                mock.patch.object(notify.subprocess, "run", side_effect=FileNotFoundError("xdg-mime")):
            self.assertFalse(notify.obsidian_installed())


class WindowHelperTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("app_features", ROOT / "bin" / "app.py")
        self.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.app)

    def test_a_search_hit_finds_its_line_in_the_note(self):
        plays = [(0, 9, "/a/one.wav", 0), (20, 29, "/a/one.wav", 30), (40, 49, "/a/one.wav", 60),
                 (60, 69, "/a/two.wav", 45)]
        find = self.app.nearest_play
        self.assertEqual(find(plays, "/a/one.wav", 60), 2)
        self.assertEqual(find(plays, "/a/one.wav", 59.8), 2, "the index rounds; the note does not")
        self.assertEqual(find(plays, "/a/one.wav", 44), 1, "the line that was being spoken")
        self.assertEqual(find(plays, "/a/two.wav", 50), 3, "the right recording of a session note")
        self.assertEqual(find(plays, "/a/renamed.opus", 31), 1, "compressed since: matched on time")
        self.assertIsNone(find([], "/a/one.wav", 10))
        self.assertIsNone(find(plays, "/a/one.wav", None))

    def test_a_session_row_shows_its_title_first(self):
        labels = self.app.session_labels
        base = {"started_at": "2026-09-05T09:00:00", "ended_at": "2026-09-05T09:30:00",
                "note_name": "2026-09-05 0900 session"}
        self.assertEqual(labels(base), ("2026-09-05 09:00 to 09:30", "2026-09-05 0900 session"))
        self.assertEqual(labels({**base, "title": "Roof estimate"}), ("Roof estimate", "2026-09-05 09:00 to 09:30"))

    def test_the_kind_picker_lists_the_usual_one_first_and_once(self):
        kinds = [{"name": "general", "label": "General"}, {"name": "phone-call", "label": "Phone call"}]
        choices = self.app.template_choices
        self.assertEqual(choices({"templates": kinds, "template": "general"}),
                         [("", "Usual layout (General)"), ("phone-call", "As: Phone call")])
        self.assertEqual(choices({"templates": kinds, "template": "phone-call"}),
                         [("", "Usual layout (Phone call)"), ("general", "As: General")])
        self.assertEqual(choices(None), [("", "Usual layout (General)")])

    def test_open_follow_ups_are_the_unticked_ones(self):
        items = [{"text": "a", "done": False}, {"text": "b", "done": True}, {"text": "c", "done": False}]
        self.assertEqual([i["text"] for i in self.app.open_followups(items)], ["a", "c"])
        self.assertEqual([i["text"] for i in self.app.open_followups(items, 1)], ["a"])
        self.assertEqual(self.app.open_followups(None), [])

    def test_both_front_ends_send_a_search_hit_to_its_line(self):
        page = (ROOT / "panel" / "index.html").read_text(encoding="utf-8")
        for expected in ('data-at="${Number(h.start_seconds) || 0}"', "function lineFor(links, moment)",
                         "viewNote(t.dataset.note, moment)", 'data-playnow="1"',
                         "template: templateChoice()", 'api("/api/followup"', "data-rename="):
            self.assertIn(expected, page, expected)
        window = (ROOT / "bin" / "app.py").read_text(encoding="utf-8")
        for expected in ("self.view_note(n, at=m)", "self.view_note(n, at=m, play=True)",
                         "target.jump_to(at[0], at[1], play)", 'api.request("/api/followup"',
                         'self.start_job("rename"'):
            self.assertIn(expected, window, expected)


if __name__ == "__main__":
    unittest.main()
