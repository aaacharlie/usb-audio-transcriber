#!/usr/bin/env python3
"""Group transcribed recordings into sessions and write one note per session.

Voice-activated recorders split a meeting or a class into many files. A session
note stitches them back together in order, links every transcript note, and,
with an OpenRouter key, adds an AI summary of the whole session.
"""
import argparse
import fcntl
import hashlib
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify
from llm import GENERAL, TITLE_INSTRUCTION, backend_from_config, checkboxes, split_title, \
    split_windows, summary_templates
from model_profiles import artifact_path, completed_layout, gave_up, profiles_for_config
from pipeline_config import ASSETS, ROOT, load, log, sync_directory

CFG = load()
VAULT = Path(CFG["VAULT_DIR"])
QUEUE = Path(CFG["QUEUE_DIR"])
STATE_DB = Path(CFG["STATE_DB"])
PROFILES = profiles_for_config(CFG)
COMPARISON = len(PROFILES) > 1
ENABLED = CFG.get("SESSION_NOTES", "1").strip() == "1"
GAP = timedelta(minutes=int(CFG.get("SESSION_GAP_MIN", "20") or 20))
# On an installation with history, sessions that ended more than this many
# days ago get a note but no automatic AI summary (empty = summarize all).
BACKFILL_DAYS = CFG.get("SESSION_BACKFILL_DAYS", "7").strip()
BACKFILL = timedelta(days=int(BACKFILL_DAYS)) if BACKFILL_DAYS else None
BACKEND = backend_from_config(
    CFG, model_override=CFG.get("SESSION_SUMMARY_MODEL", "").strip() or None)
SUMMARY_MODEL = BACKEND.describe() if BACKEND else "none"
SUMMARIZE = CFG.get("SESSION_SUMMARY", "1").strip() == "1" and BACKEND is not None
SUBJECT = CFG.get("SESSION_SUBJECT", "").strip() or "the subject matter of these recordings"
# The bundled prompt ships with the program (ASSETS), not in the data folder.
PROMPT_FILE = Path(CFG.get("SESSION_PROMPT_FILE", "").strip()
                   or ASSETS / "prompts" / "session-summary.md")
# The kind of recording to summarize as ("phone-call", "site-visit", ...): a
# prompt from prompts/templates/. Empty or "general" means the prompt above.
TEMPLATE = CFG.get("SESSION_TEMPLATE", "").strip().lower()
# Session notes have a lock of their own. The cycle lock is held for a whole
# transcription, which can take an hour: a Summarize pressed meanwhile must not
# wait for that, only for another run of this script.
LOCK_FILE = ROOT / "var" / "state" / "sessions.lock"
LOCK_WAIT = int(os.environ.get("USB_AUDIO_TRANSCRIBER_LOCK_WAIT", "300") or 300)
WINDOW = int(CFG.get("MAP_WINDOW_CHARS", "80000"))
NO_BACKEND_HINT = (
    "> No AI summary was generated because no summary backend is configured. "
    "Paste the combined transcript below into an AI model together with the "
    "prompt in prompts/session-summary.md, or run setup.py (or set "
    "SUMMARY_BACKEND in config.env) to have it done automatically."
)


def call_llm(prompt, max_tokens=2000):
    """Send one prompt to the configured session summary backend."""
    return BACKEND.complete(prompt, max_tokens=max_tokens)


def hhmmss(seconds):
    return str(timedelta(seconds=int(seconds or 0)))


def transcript_profile():
    """Session notes use the most accurate configured pass."""
    return PROFILES[-1]


FAILED_MARK = "> AI summary failed ("
FAILED_MEMBER = "> This recording could not be transcribed"
DATED_HEADING = "# Session - "  # the heading of a note that has no title (yet)
# A summary that failed (the machine was offline, the service was busy) is tried
# again by later cycles: 5 minutes after the failure, then 15, 45, and 135, at
# most RETRY_LIMIT attempts in all. `sessions.py retry` remains for the rest.
RETRY_LIMIT = 5
RETRY_FIRST_WAIT = timedelta(minutes=5)


def init_db(con):
    con.execute(
        """CREATE TABLE IF NOT EXISTS sessions (
               id TEXT PRIMARY KEY, started_at TEXT, ended_at TEXT, members TEXT,
               note TEXT, summarized INTEGER DEFAULT 0, created_at TEXT
           )"""
    )
    present = {row[1] for row in con.execute("PRAGMA table_info(sessions)")}
    for name, kind in (("summary_status", "TEXT"), ("summary_attempts", "INTEGER DEFAULT 0"),
                       ("summary_tried_at", "TEXT"), ("title", "TEXT"),
                       ("title_manual", "INTEGER DEFAULT 0")):
        if name not in present:  # databases made before automatic retries, or before titles
            con.execute(f"ALTER TABLE sessions ADD COLUMN {name} {kind}")
    con.commit()


def locked_digests(con):
    """Recordings already placed in a session note stay there."""
    locked = set()
    for (members,) in con.execute("SELECT members FROM sessions"):
        locked.update(json.loads(members))
    return locked


def load_recordings(con, digests=None, exclude=()):
    """Return recordings as dicts sorted by start time.

    Incomplete recordings (still queued or mid-transcription) are included with
    ``complete=False`` so a session is not closed while part of it is pending.
    A recording set aside after repeated failures counts as complete, with the
    status "failed", so one unreadable file does not hold its session back.
    `exclude` skips digests before any file is read: the timer runs this every
    minute, and recordings already in a session note need no second look.
    """
    try:
        rows = con.execute(
            "SELECT sha256, archived_to FROM seen WHERE archived_to IS NOT NULL"
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    profile = transcript_profile()
    recordings = []
    for digest, archived in rows:
        if digest in exclude or (digests is not None and digest not in digests):
            continue
        audio = Path(archived)
        try:
            end = datetime.fromtimestamp(audio.stat().st_mtime)
        except OSError:
            continue
        record = {"digest": digest, "audio": audio, "note": None, "segments": [],
                  "duration": 0.0, "status": "pending", "complete": False,
                  "queued": (QUEUE / audio.name).is_symlink() or (QUEUE / audio.name).exists()}
        layout = completed_layout(audio, profile, COMPARISON)
        if layout is not None:
            try:
                data = json.loads(artifact_path(audio, profile, ".json", layout)
                                  .read_text(encoding="utf-8"))
                marker = json.loads(
                    artifact_path(audio, profile, ".complete.json", layout)
                    .read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                data, marker = {}, {}
            else:
                record.update(
                    note=Path(marker["note"]) if marker.get("note") else None,
                    segments=data.get("segments", []),
                    duration=float(data.get("duration") or 0),
                    status=data.get("status", "complete"),
                    complete=True,
                )
        else:
            failure = gave_up(audio)
            if failure:
                record.update(status="failed", complete=True,
                              error=failure.get("error", ""))
        record["end"] = end
        record["start"] = end - timedelta(seconds=record["duration"])
        recordings.append(record)
    recordings.sort(key=lambda item: (item["start"], item["end"]))
    return recordings


def group_sessions(recordings, gap=None):
    """Split recordings into sessions wherever the silence between them exceeds gap."""
    gap = GAP if gap is None else gap
    sessions, current, current_end = [], [], None
    for record in recordings:
        # A recording still in the queue has no known length yet, so its start
        # is unknown: it stays with the group before it, which then waits. Once
        # it is transcribed its real start decides. (One that is neither done
        # nor queued will not finish by itself and holds only its own group.)
        waiting = not record.get("complete", True) and record.get("queued", False)
        if current and not waiting and record["start"] - current_end > gap:
            sessions.append(current)
            current, current_end = [], None
        current.append(record)
        current_end = record["end"] if current_end is None else max(current_end, record["end"])
    if current:
        sessions.append(current)
    return sessions


def session_id(members):
    joined = "\n".join(sorted(member["digest"] for member in members))
    return hashlib.sha256(joined.encode("utf-8")).hexdigest()[:16]


def note_title(record):
    return record["note"].stem if record["note"] else record["audio"].name


def llm_input(members):
    """Plain, compact text for the model: one block per recording, in order."""
    blocks = []
    for number, record in enumerate(members, 1):
        header = (f"=== Recording {number}: {record['start']:%Y-%m-%d %H:%M} to "
                  f"{record['end']:%H:%M} ({note_title(record)}) ===")
        lines = [header]
        if record["status"] == "failed":
            lines.append("(this recording could not be transcribed)")
        elif record["status"] == "no_speech" or not record["segments"]:
            lines.append("(no speech detected)")
        for segment in record["segments"]:
            speaker = segment.get("speaker")
            label = f"{speaker}: " if speaker else ""
            lines.append(f"[{hhmmss(segment['start'])}] {label}{segment['text'].strip()}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def use_template(name):
    """Summarize as another kind of recording for this run (the panel's choice)."""
    global TEMPLATE
    TEMPLATE = (name or "").strip().lower()
    prompt_file()  # an unknown name is said now, not after a model was asked


def prompt_file():
    """The prompt this run summarizes with: the template for the kind of
    recording that was asked for or configured, otherwise your own prompt
    file or the general prompt."""
    if TEMPLATE and TEMPLATE != GENERAL:
        templates = summary_templates()
        if TEMPLATE not in templates:
            raise ValueError(f"there is no summary template named {TEMPLATE!r}; "
                             f"there are: {', '.join(sorted(templates))}")
        return templates[TEMPLATE]
    return PROMPT_FILE


def load_template():
    template = prompt_file().read_text(encoding="utf-8")
    return template.replace("{subject}", SUBJECT) + TITLE_INSTRUCTION


def summarize_session(text):
    """Summarize one session's transcripts; long sessions go through map-reduce."""
    template = load_template()
    if len(text) <= WINDOW:
        return call_llm(f"{template}\n\nTRANSCRIPTS:\n\n{text}", max_tokens=4000)
    windows = split_windows(text, WINDOW)
    log(f"  long session: map-reduce over {len(windows)} windows")
    partials = []
    for number, chunk in enumerate(windows, 1):
        partials.append(call_llm(
            f"This is part {number} of {len(windows)} of the transcripts from one "
            "session. Summarize this part in detail and in order, keeping names, "
            "numbers, dates, decisions, and open questions. Output Markdown bullet "
            f"points only.\n\nPART {number}:\n{chunk}", max_tokens=2000))
    joined = "\n\n".join(f"PART {number} NOTES:\n{partial}"
                         for number, partial in enumerate(partials, 1))
    return call_llm(
        f"{template}\n\nThe transcripts were too long to send at once, so below are "
        "detailed, in-order notes on each part instead of the raw text. Treat them "
        f"as the transcripts.\n\nPART NOTES:\n\n{joined}", max_tokens=4000)


def write_private_text(path, text):
    """Atomically and durably write sensitive text with user-only permissions."""
    import os
    temp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        temp.write_text(text, encoding="utf-8")
        temp.chmod(0o600)
        with temp.open("rb") as handle:
            os.fsync(handle.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)
    sync_directory(path.parent)


def writable(folder):
    """Whether a note can be written into `folder` right now. Asked before a
    model is: a summary that cannot be saved is paid for again every minute."""
    probe = folder / f".write-test.{os.getpid()}.tmp"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe.write_text("", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        try:
            probe.unlink(missing_ok=True)
        except OSError:
            pass
        return False


# The one line a note without a summary carries in its Summary section.
PLACEHOLDERS = ("> AI summary failed (", "> No AI summary", "> AI summary skipped:",
                "> AI summaries are turned off")


def set_title(lines, title):
    """Give a note (as a list of lines) its title, and change nothing else: in
    the front matter as `title` and as an alias, which is how Obsidian finds a
    note under another name than its file's; and as the heading, when the
    heading is still one this program wrote."""
    if not lines or lines[0] != "---" or "---" not in lines[1:]:
        return
    close = lines.index("---", 1)
    quoted = json.dumps(title, ensure_ascii=False)
    was = None
    for index in range(1, close):
        if lines[index].startswith("title:"):
            was = lines[index][len("title:"):].strip()
            lines[index] = f"title: {quoted}"
            break
    else:
        lines.insert(close, f"title: {quoted}")
        close += 1
    for index in range(1, close):
        if lines[index].startswith("aliases:"):
            if was is not None and lines[index][len("aliases:"):].strip() == f"[{was}]":
                lines[index] = f"aliases: [{quoted}]"  # ours; a list its owner wrote is left alone
            break
    else:
        lines.insert(close, f"aliases: [{quoted}]")
        close += 1
    for index in range(close + 1, len(lines)):
        line = lines[index]
        if line.startswith("## "):
            break
        if line.startswith("# "):
            if line.startswith(DATED_HEADING):
                lines[index:index + 1] = [f"# {title}", "", f"*{line[len(DATED_HEADING):]}*"]
            elif was is not None and json.dumps(line[2:], ensure_ascii=False) == was:
                lines[index] = f"# {title}"
            break


def summary_into(text, summary_md, model, title=None):
    """The note `text` with a new summary, and nothing else changed: what its
    owner typed stays. The summary takes the place of the line that said why
    there was none; in a note that already has a summary it replaces what is
    between the Summary and Recordings headings. None when the note no longer
    has that shape, so the caller writes it afresh."""
    lines = text.split("\n")
    if lines.count("## Summary") != 1 or lines.count("## Recordings") != 1:
        return None
    top, bottom = lines.index("## Summary"), lines.index("## Recordings")
    if top > bottom:
        return None
    marks = [index for index in range(top + 1, bottom) if lines[index].startswith(PLACEHOLDERS)]
    if len(marks) == 1:
        lines[marks[0]] = summary_md
    elif marks:
        return None
    else:
        lines[top + 1:bottom] = ["", summary_md, ""]
    for index, line in enumerate(lines[:top]):
        if line.startswith("summary_model: "):
            lines[index] = f"summary_model: {model}"
            break
    if title:
        set_title(lines, title)
    return "\n".join(lines)


def unique_note_path(start):
    base = f"{start:%Y-%m-%d} {start:%H%M} session"
    note = VAULT / f"{base}.md"
    number = 1
    while note.exists():
        note = VAULT / f"{base} {number}.md"
        number += 1
    return note


def render_note(members, summary_md, summary_status, ident, title=None):
    start = min(member["start"] for member in members)
    end = max(member["end"] for member in members)
    duration = sum(member["duration"] for member in members)
    speech = sum(segment["end"] - segment["start"]
                 for member in members for segment in member["segments"])
    lines = [
        "---",
        f"date: {start:%Y-%m-%d}",
        f"time: {start:%H:%M}",
        "type: session",
        f"recordings: {len(members)}",
        f"duration_min: {round(duration / 60, 1)}",
        f"speech_min: {round(speech / 60, 1)}",
        f"session_id: {ident}",
        f"summary_model: {SUMMARY_MODEL if summary_status == 'ok' else 'none'}",
        "tags: [session, inbox]",
        "---",
        "",
        f"{DATED_HEADING}{start:%A, %B %d %Y}, {start:%H:%M} to {end:%H:%M}",
        "",
        "## Summary",
        "",
    ]
    if title:
        set_title(lines, title)
    if summary_status == "ok":
        lines += [summary_md, ""]
    elif summary_status == "failed":
        lines += [f"{FAILED_MARK}{' '.join(str(summary_md).split())}). It is tried again automatically "
                  "over the next few hours; after that, run `sessions.py retry` (or "
                  "Summarize in the panel) once the problem is fixed.", ""]
    elif summary_status == "disabled":
        lines += ["> AI summaries are turned off (SESSION_SUMMARY=0).", ""]
    elif summary_status == "empty":
        lines += ["> No AI summary: no speech was transcribed in this session.", ""]
    elif summary_status == "backfill":
        lines += [f"> AI summary skipped: this session ended more than {BACKFILL_DAYS} "
                  "days before it was written (SESSION_BACKFILL_DAYS). Run "
                  "`sessions.py retry` to summarize older sessions on demand.", ""]
    else:
        lines += [NO_BACKEND_HINT, ""]
    lines += ["## Recordings", ""]
    for member in members:
        minutes = round(member["duration"] / 60)
        link = f"[[{member['note'].stem}]]" if member["note"] else member["audio"].name
        lines.append(f"- {link} {member['start']:%H:%M} to {member['end']:%H:%M} "
                     f"({minutes} min)")
    lines += ["", "---", "", "## Combined transcript", ""]
    for member in members:
        lines += [f"### {member['start']:%H:%M} - {note_title(member)}", ""]
        if member["status"] == "failed":
            lines += [FAILED_MEMBER +
                      f" ({member.get('error') or 'see var/logs/pipeline.log'})."
                      " The audio is kept in the archive.", ""]
        elif member["status"] == "no_speech" or not member["segments"]:
            lines += ["> No speech was detected in this recording.", ""]
        for segment in member["segments"]:
            speaker = segment.get("speaker")
            label = f" {speaker}:" if speaker else ""
            lines += [f"**[{hhmmss(segment['start'])}]{label}** "
                      f"{segment['text'].strip()}", ""]
    return "\n".join(lines)


def use_backend(name):
    """Switch the summary backend for this run (the panel's per-run choice)."""
    global BACKEND, SUMMARY_MODEL, SUMMARIZE
    config = dict(CFG)
    config["SUMMARY_BACKEND"] = name
    BACKEND = backend_from_config(
        config, model_override=CFG.get("SESSION_SUMMARY_MODEL", "").strip() or None)
    SUMMARY_MODEL = BACKEND.describe() if BACKEND else "none"
    SUMMARIZE = CFG.get("SESSION_SUMMARY", "1").strip() == "1" and BACKEND is not None


def build_summary(members, force=False, manual=False):
    """Return (markdown, status, title). Status is ok, failed, disabled,
    no_backend, backfill, or empty; the title is what the model called the
    session, or None.

    `force` ignores the backfill age limit; `manual` also ignores
    SESSION_SUMMARY=0, because a person asked for this one explicitly.
    """
    if BACKEND is None:
        return None, "no_backend", None
    if not SUMMARIZE and not manual:
        return None, "disabled", None
    if not any(member["segments"] for member in members):
        return None, "empty", None  # silence or failed recordings: nothing to send to a model
    if not force and BACKFILL is not None:
        ended = max(member["end"] for member in members)
        if ended < datetime.now() - BACKFILL:
            return None, "backfill", None
    try:
        title, summary = split_title(summarize_session(llm_input(members)))
        # Follow-ups become checkboxes, which Obsidian shows as tasks to tick.
        return checkboxes(summary), "ok", title
    except Exception as exc:  # network, quota, or model errors must not lose the note
        log(f"  session summary failed ({exc}) - writing the note without it")
        return str(exc), "failed", None


def write_session(con, members, note=None, force=False, manual=False):
    ident = session_id(members)
    start = min(member["start"] for member in members)
    end = max(member["end"] for member in members)
    if not writable(note.parent if note is not None else VAULT):
        log(f"  the notes folder cannot be written ({note.parent if note is not None else VAULT}); "
            "this session note waits until it can")
        return None
    summary_md, status, title = build_summary(members, force, manual)
    # Attempts count the times a model was actually asked.
    earlier = con.execute("SELECT summary_attempts, title, title_manual FROM sessions WHERE id=?",
                          (ident,)).fetchone()
    attempts = ((earlier[0] or 0) if earlier else 0) + (1 if status in ("ok", "failed") else 0)
    # A title its owner typed (Rename) is kept; so is the last one when the
    # model sent none this time.
    renamed = bool(earlier and earlier[2])
    if earlier and (renamed or not title):
        title = earlier[1]
    tried_at = datetime.now().isoformat(timespec="seconds")
    if status != "ok" and note is not None and note.exists():
        # A re-run that produced no summary (failed, no backend, disabled) must
        # not replace a note that may already carry one.
        if status == "failed":
            con.execute("UPDATE sessions SET summary_attempts=?, summary_tried_at=? WHERE id=?",
                        (attempts, tried_at, ident))
            con.commit()
        log(f"  no new summary ({status}); keeping the existing note unchanged: {note.name}")
        return note
    if note is None and any(member["digest"] in locked_digests(con) for member in members):
        log("  a recording of this session was written by another run meanwhile; skipping")
        return None
    fresh = None
    if note is not None and status == "ok" and note.exists():
        # A summary asked for on a note that exists (Summarize, retry): only the
        # summary changes, so remarks typed into the note are not thrown away.
        try:
            text = note.read_text(encoding="utf-8")
            # Unless the note still says a recording could not be transcribed
            # that since was: then its transcript part is out of date as well.
            if (FAILED_MEMBER in text) == any(m["status"] == "failed" for m in members):
                fresh = summary_into(text, summary_md, SUMMARY_MODEL, None if renamed else title)
        except (OSError, UnicodeDecodeError):
            fresh = None
    note = note or unique_note_path(start)
    write_private_text(note, fresh or render_note(members, summary_md, status, ident, title))
    con.execute(
        "INSERT OR REPLACE INTO sessions "
        "(id, started_at, ended_at, members, note, summarized, created_at, "
        "summary_status, summary_attempts, summary_tried_at, title, title_manual) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (ident, start.isoformat(timespec="seconds"), end.isoformat(timespec="seconds"),
         json.dumps([member["digest"] for member in members]), str(note),
         1 if status == "ok" else 0, datetime.now().isoformat(timespec="seconds"),
         status, attempts, tried_at, title, 1 if renamed else 0),
    )
    con.commit()
    log(f"  session note ({len(members)} recording(s), summary: {status}) -> {note.name}"
        + (f" ({title})" if title else ""))
    return note


def title_of(con, note):
    """What to call a session note in a notification: its title, or its file name."""
    row = con.execute("SELECT title FROM sessions WHERE note=?", (str(note),)).fetchone()
    return (row[0] if row and row[0] else None) or note.stem


def auto(con, force=False):
    """Write notes for every session whose recordings are all transcribed.
    `force` summarizes however old the session is (a rebuild asked for it)."""
    recordings = load_recordings(con, exclude=locked_digests(con))
    written = []
    for members in group_sessions(recordings):
        if not all(member["complete"] for member in members):
            log(f"  session starting {members[0]['start']:%Y-%m-%d %H:%M} is still "
                "being transcribed; waiting")
            continue
        note = write_session(con, members, force=force)
        if note is not None:
            written.append(note)
    if len(written) > 3:
        # A first run over history can write dozens of notes; one notification.
        notify.send("Session notes written", f"{len(written)} session notes in {VAULT.name}",
                    open_path=VAULT, config=CFG)
    else:
        for note in written:
            notify.send("Session note ready", title_of(con, note), open_path=note, config=CFG)
    if not written:
        log("No new sessions to write.")
    retry_due(con)
    return written


def retry_due(con, now=None):
    """Try again the summaries that failed, once their wait is over (see RETRY_LIMIT).

    The note is not rewritten: the summary takes the place of the one line that
    reported the failure, so anything typed into the note meanwhile stays. A note
    whose failure line is gone was edited by its owner and is left alone for good.
    """
    if not SUMMARIZE:
        return []
    now = now or datetime.now()
    rows = con.execute(
        "SELECT id, members, note, summary_attempts, summary_tried_at, title_manual FROM sessions "
        "WHERE summarized=0 AND summary_status='failed' AND summary_attempts < ?",
        (RETRY_LIMIT,)).fetchall()
    summarized = []
    for ident, members_json, note, attempts, tried_at, renamed in rows:
        attempts = attempts or 1
        try:
            waited = now - datetime.fromisoformat(tried_at)
        except (TypeError, ValueError):
            continue
        if waited < RETRY_FIRST_WAIT * 3 ** (attempts - 1):
            continue
        note = Path(note)

        def wait_again():
            con.execute("UPDATE sessions SET summary_tried_at=? WHERE id=?",
                        (now.isoformat(timespec="seconds"), ident))
            con.commit()

        def give_up(why):
            log(f"  the summary of {note.name} is not tried again automatically: {why}")
            con.execute("UPDATE sessions SET summary_attempts=? WHERE id=?", (RETRY_LIMIT, ident))
            con.commit()

        def failure_line():
            """Where the note reports the failure, or None when it no longer does."""
            lines = note.read_text(encoding="utf-8").split("\n")
            marks = [index for index, line in enumerate(lines) if line.startswith(FAILED_MARK)]
            return (lines, marks[0]) if len(marks) == 1 else None

        try:
            found = failure_line()
        except FileNotFoundError:
            if note.parent.is_dir():
                give_up("the note was renamed or removed")
            else:  # the whole notes folder is away (an unmounted or network drive)
                log(f"  {note.parent} is not there; the summary of {note.name} waits")
                wait_again()
            continue
        except (OSError, UnicodeDecodeError) as exc:
            log(f"  {note.name} cannot be read right now ({exc}); its summary waits")
            wait_again()
            continue
        if found is None:
            give_up("the line that reported the failure was edited or removed")
            continue
        if not writable(note.parent):
            log(f"  {note.parent} cannot be written; the summary of {note.name} waits")
            wait_again()
            continue
        digests = set(json.loads(members_json))
        members = load_recordings(con, digests)
        if len(members) != len(digests) or not all(m["complete"] for m in members):
            continue
        log(f"  trying the summary of {note.name} again (attempt {attempts + 1})")
        summary_md, status, title = build_summary(members, force=True)
        if renamed:
            title = None  # its owner named this session; that name stays
        stamp = datetime.now().isoformat(timespec="seconds")
        if status != "ok":
            con.execute("UPDATE sessions SET summary_attempts=?, summary_tried_at=? WHERE id=?",
                        (attempts + 1, stamp, ident))
            con.commit()
            continue
        # The attempt is on record before the note is touched: a write that
        # fails must not make the next cycle ask (and pay) the model again.
        con.execute("UPDATE sessions SET summary_attempts=?, summary_tried_at=? WHERE id=?",
                    (attempts + 1, stamp, ident))
        con.commit()
        # The model took seconds or minutes. The note is read again now, so
        # that whatever was typed into it meanwhile is kept.
        try:
            found = failure_line()
        except (OSError, UnicodeDecodeError) as exc:
            log(f"  {note.name} cannot be read any more ({exc}); the summary is tried again later")
            continue
        if found is None:
            give_up("the line that reported the failure was edited or removed meanwhile")
            continue
        lines, mark = found
        lines[mark] = summary_md
        for index, line in enumerate(lines[:mark]):
            if line == "summary_model: none":
                lines[index] = f"summary_model: {SUMMARY_MODEL}"
                break
        if title:
            set_title(lines, title)
        try:
            write_private_text(note, "\n".join(lines))
        except OSError as exc:
            log(f"  {note.name} could not be written ({exc}); the summary is tried again later")
            continue
        con.execute("UPDATE sessions SET summarized=1, summary_status='ok', "
                    "title=COALESCE(?, title) WHERE id=?", (title, ident))
        con.commit()
        log(f"  summary added -> {note.name}")
        summarized.append(note)
        notify.send("Session summary added", title_of(con, note), open_path=note, config=CFG)
    return summarized


def require_backend():
    """A manual summary with no usable backend must stop, not rewrite notes."""
    if BACKEND is None:
        log("No usable summary backend: pick one that is set up (SUMMARY_BACKEND, or "
            "--backend with its settings filled in). Nothing was changed.")
        return False
    return True


def retry(con):
    """Add summaries to session notes that were written without one."""
    if not require_backend():
        return None
    if not SUMMARIZE:
        log("Session summaries are turned off (SESSION_SUMMARY=0). Nothing was changed.")
        return None
    rows = con.execute(
        "SELECT id, members, note FROM sessions WHERE summarized=0"
    ).fetchall()
    written = []
    for ident, members_json, note in rows:
        digests = set(json.loads(members_json))
        members = load_recordings(con, digests)
        if len(members) != len(digests) or not all(m["complete"] for m in members):
            log(f"  session {ident}: recordings missing or incomplete, skipping")
            continue
        written.append(write_session(con, members, note=Path(note), force=True))
    if not written:
        log("No session notes were waiting for a summary.")
    return written


def summarize_selected(con, idents):
    """Summarize chosen sessions now, rewriting their notes in place."""
    if not require_backend():
        return None
    written = []
    for ident in idents:
        row = con.execute("SELECT members, note FROM sessions WHERE id=?", (ident,)).fetchone()
        if not row:
            log(f"  session {ident}: not found")
            continue
        members_json, note = row
        digests = set(json.loads(members_json))
        members = load_recordings(con, digests)
        if len(members) != len(digests) or not all(m["complete"] for m in members):
            log(f"  session {ident}: recordings missing or incomplete, skipping")
            continue
        written.append(write_session(con, members, note=Path(note), force=True, manual=True))
    if not written:
        log("No sessions were summarized.")
    return written


def rename(con, ident, title):
    """Give a session the title its owner chose. Later summaries keep it."""
    title = " ".join((title or "").split())[:120]
    if not title:
        log("A title cannot be empty. Nothing was changed.")
        return None
    row = con.execute("SELECT note FROM sessions WHERE id=?", (ident,)).fetchone()
    if not row:
        log(f"  session {ident}: not found")
        return None
    note = Path(row[0])
    try:
        lines = note.read_text(encoding="utf-8").split("\n")
        set_title(lines, title)
        write_private_text(note, "\n".join(lines))
    except (OSError, UnicodeDecodeError) as exc:
        # The list in the panel can still show the name; the note is as it was.
        log(f"  {note.name} could not be updated ({exc}); the title is kept for the panel only")
    con.execute("UPDATE sessions SET title=?, title_manual=1 WHERE id=?", (title, ident))
    con.commit()
    log(f"  {note.name} is now titled: {title}")
    return note


def rebuild(con, date):
    """Forget the sessions that started on a date and regenerate them. Returns
    None, changing nothing, when that would throw summaries away for good."""
    rows = con.execute(
        "SELECT id, note, members FROM sessions WHERE started_at LIKE ?", (f"{date}%",)
    ).fetchall()
    for _ident, note, members_json in rows:
        digests = set(json.loads(members_json))
        members = load_recordings(con, digests)
        if not all(member["complete"] for member in members):
            # Its note would be deleted now and could only come back after the
            # next cycle, by then without the summary a rebuild is owed.
            log(f"A recording of {Path(note).name} is still waiting to be transcribed. "
                "Run the rebuild again after the next cycle. Nothing was changed.")
            return None
    summarized = con.execute(
        "SELECT COUNT(*) FROM sessions WHERE started_at LIKE ? AND summarized=1", (f"{date}%",)
    ).fetchone()[0]
    if summarized and not SUMMARIZE:
        # The old notes are deleted before the new ones are written; without a
        # backend the new ones could never get their summaries back.
        log(f"{summarized} session(s) on {date} have an AI summary and no summary backend is "
            "usable right now, so rebuilding would lose them. Nothing was changed.")
        return None
    for ident, note, _members in rows:
        Path(note).unlink(missing_ok=True)
        con.execute("DELETE FROM sessions WHERE id=?", (ident,))
    con.commit()
    log(f"Forgot {len(rows)} session(s) starting on {date}; regenerating.")
    # The old notes are gone, summaries included: the regenerated ones get a
    # summary even when the day is older than SESSION_BACKFILL_DAYS.
    return auto(con, force=bool(rows))


class Busy(Exception):
    """Another run of this script still holds the sessions lock."""


def hold_sessions_lock(wait=None):
    """Take the sessions lock so two runs (the timer's cycle, a panel job, a
    terminal) never write the same note twice or pay for a summary twice.
    Returns the open handle; raises Busy when the other run outlasts the wait."""
    wait = LOCK_WAIT if wait is None else wait
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    handle = open(LOCK_FILE, "w")
    deadline = time.monotonic() + wait
    announced = False
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return handle
        except BlockingIOError:
            if time.monotonic() >= deadline:
                handle.close()
                raise Busy(f"another session-notes run is still working after {wait}s")
            if not announced:
                log("Waiting for another session-notes run to finish...")
                announced = True
            time.sleep(1)


def test_backend():
    """Send a tiny prompt through the configured backend and show what came back."""
    if BACKEND is None:
        print("No summary backend is configured (SUMMARY_BACKEND). Summaries are off.")
        return 1
    print(f"Backend: {BACKEND.describe()}")
    try:
        reply = BACKEND.complete("Reply with exactly the word OK and nothing else.",
                                 max_tokens=20)
    except Exception as exc:
        print(f"FAILED: {exc}")
        return 1
    print(f"Reply: {reply[:200]}")
    return 0


def list_sessions(con):
    rows = con.execute(
        "SELECT started_at, ended_at, members, summarized, note, id, title FROM sessions "
        "ORDER BY started_at"
    ).fetchall()
    for started, ended, members, summarized, note, ident, title in rows:
        count = len(json.loads(members))
        print(f"{started} to {ended[11:16]}  {count:2} recording(s)  "
              f"summary: {'yes' if summarized else 'no'}  {Path(note).name}  id={ident}"
              + (f"  {title}" if title else ""))
    if not rows:
        print("No session notes yet.")
    return rows


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="auto",
                        choices=("auto", "list", "retry", "rebuild", "summarize", "title",
                                 "templates", "test-backend"))
    parser.add_argument("--date", help="YYYY-MM-DD, required for rebuild")
    parser.add_argument("--id", action="append", default=[], metavar="SESSION_ID",
                        help="session to summarize (repeatable); ids are in `list`")
    parser.add_argument("--backend", choices=("command", "openai", "openrouter"),
                        help="use this summary backend for this run only")
    parser.add_argument("--template", metavar="NAME",
                        help="summarize as this kind of recording for this run only "
                             "(see `templates`), for example phone-call")
    parser.add_argument("--set", dest="new_title", metavar="TITLE",
                        help="with `title --id ID`: the session's new title")
    args = parser.parse_args(argv)
    if args.command == "templates":
        for name, path in summary_templates().items():
            print(f"{name:14} {path}")
        return 0
    if args.command == "title" and (len(args.id) != 1 or not (args.new_title or "").strip()):
        parser.error('title needs one --id and --set "the new title"')
    try:
        # --template for this run; otherwise the configured kind. A name that is
        # no template is said at once, before a model is asked.
        use_template(args.template if args.template is not None else CFG.get("SESSION_TEMPLATE", ""))
    except ValueError as exc:
        parser.error(str(exc))
    if args.command == "rebuild":
        if not args.date:
            parser.error("rebuild needs --date YYYY-MM-DD")
        try:  # "2026-12-1" means the 1st; "2026-12-0" must not match the 1st to the 9th
            args.date = datetime.strptime(args.date.strip(), "%Y-%m-%d").strftime("%Y-%m-%d")
        except ValueError:
            parser.error(f"--date {args.date!r} is not a date; write it as YYYY-MM-DD")
    if args.command == "summarize" and not args.id:
        parser.error("summarize needs at least one --id")
    if args.backend:
        use_backend(args.backend)
    if args.command == "auto" and not ENABLED:
        log("Session notes are disabled (SESSION_NOTES=0).")
        return 0
    if args.command == "test-backend":
        return test_backend()
    if args.command in ("retry", "summarize") and not require_backend():
        return 1  # said at once, not after waiting for a lock
    STATE_DB.parent.mkdir(parents=True, exist_ok=True)
    lock = None
    if args.command != "list":
        try:
            lock = hold_sessions_lock()
        except Busy as exc:
            if os.environ.get("USB_AUDIO_TRANSCRIBER_IN_CYCLE"):
                # Inside the timer's cycle a busy lock is not a failure: the
                # next cycle, a minute later, writes whatever is still missing.
                log(f"Session notes skipped this cycle: {exc}.")
                return 0
            raise SystemExit(f"{exc}; try again when it has finished")
    con = sqlite3.connect(STATE_DB)
    outcome = 0
    try:
        init_db(con)
        if args.command == "auto":
            auto(con)
        elif args.command == "list":
            list_sessions(con)
        elif args.command == "retry":
            began = datetime.now().isoformat(timespec="seconds")
            outcome = 0 if retry(con) is not None else 1
            # A summary that failed is a failed run, so the panel does not say "done".
            if con.execute("SELECT COUNT(*) FROM sessions WHERE summarized=0 AND "
                           "summary_status='failed' AND summary_tried_at >= ?",
                           (began,)).fetchone()[0]:
                outcome = 1
        elif args.command == "title":
            outcome = 0 if rename(con, args.id[0], args.new_title) is not None else 1
        elif args.command == "summarize":
            outcome = 0 if summarize_selected(con, args.id) is not None else 1
            done = {row[0] for row in con.execute("SELECT id FROM sessions WHERE summarized=1")}
            if any(ident not in done for ident in args.id):
                outcome = 1
        else:
            outcome = 0 if rebuild(con, args.date) is not None else 1
    finally:
        con.close()
        if lock is not None:
            lock.close()
    return outcome


if __name__ == "__main__":
    sys.exit(main())
