#!/usr/bin/env python3
"""The control panel: a small local web app over the same scripts you can run
in a terminal.

    panel.py serve   run the server (usb-audio-transcriber-panel.service does this)
    panel.py open    make sure the server is running, then open the panel: the
                     desktop window (app.py) when the GTK bindings are installed,
                     else a browser window (Chrome, Chromium, Brave, Edge), else
                     a browser tab
    panel.py url     print the private link, for another device on your network

Every button in the panel maps to a script under bin/. The server listens on
this machine only unless PANEL_BIND says otherwise, and every request needs
the private token created at first start.
"""
import argparse
import errno
import json
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import doctor as doctor_module
import setup as setup_module
from llm import GENERAL, backend_choice, backend_from_config, summary_templates, template_label
from model_profiles import artifact_path, completed_layout, cache_path_for, gave_up, set_aside, \
    directory_size, hub_cache_root, profiles_for, profiles_for_config
import notify
from pipeline_config import ASSETS, ROOT, has_line_break, lines_of, load, log, \
    read_progress, unquote, version

CFG_PATH = ROOT / "config.env"
BIN = Path(__file__).resolve().parent


def pipeline_python():
    """The interpreter that has the pipeline's packages. `panel.py open` typed
    as the installer prints it runs under the system's python3; a server it
    started, and every job that server ran, then found no faster-whisper."""
    named = os.environ.get("USB_AUDIO_TRANSCRIBER_PYTHON", "")
    for candidate in (named, str(ROOT / "venv" / "bin" / "python")):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return sys.executable


PYTHON = pipeline_python()
PAGE = ASSETS / "panel" / "index.html"
NONCE_LIFETIME = 60  # seconds a one-time browser link stays valid
TOKEN_FILE = ROOT / "var" / "state" / "panel-token"
LOG_FILE = ROOT / "var" / "logs" / "pipeline.log"
VERSION_FILE = ROOT / "VERSION"
DEFAULT_BIND = "127.0.0.1"
DEFAULT_PORT = 8765
UNITS = {
    "timer": "usb-audio-transcriber.timer",
    "plug": "usb-audio-transcriber-plug.path",
    "service": "usb-audio-transcriber.service",
    "panel": "usb-audio-transcriber-panel.service",
}
SECRET_KEYS = ("OPENROUTER_API_KEY", "LLM_API_KEY", "HF_TOKEN")
# Browsers that can show a page as a plain window: no tabs, no address bar.
APP_WINDOW_BROWSERS = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable",
                       "brave-browser", "microsoft-edge", "microsoft-edge-stable", "vivaldi",
                       "vivaldi-stable")
# The desktop window (app.py) needs a Python with the GTK 4 and libadwaita bindings.
GI_PROBE = ("import gi; gi.require_version('Gtk', '4.0'); gi.require_version('Adw', '1'); "
            "from gi.repository import Gtk, Adw")
SECRET_PLACEHOLDER = "********"
ALLOWED_NOTE_SUFFIXES = {".md", ".txt", ".json"}
# What the audio endpoint may serve, with the type a browser needs to play it.
AUDIO_TYPES = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4", ".mp4": "audio/mp4",
               ".aac": "audio/aac", ".ogg": "audio/ogg", ".opus": "audio/ogg", ".flac": "audio/flac",
               ".wma": "audio/x-ms-wma", ".webm": "audio/webm"}

# The settings form is generated from this. Every key in config.example.env
# should appear here so nothing needs hand-editing.
SETTINGS = [
    {"title": "Where things go", "fields": [
        {"key": "VAULT_DIR", "label": "Notes folder", "type": "path",
         "help": "Transcript and session notes are written here. A folder inside your Obsidian vault works best."},
        {"key": "ARCHIVE_DIR", "label": "Archive folder", "type": "path",
         "help": "Checksum-verified copies of every recording."},
        {"key": "QUEUE_DIR", "label": "Queue folder", "type": "path",
         "help": "Recordings waiting to be transcribed."},
        {"key": "STATE_DB", "label": "State database", "type": "path",
         "help": "Deduplication, sessions, and the search index."},
        {"key": "ARCHIVE_COMPRESS_DAYS", "label": "Compress recordings older than (days)", "type": "int",
         "help": "Transcribed recordings past this age are converted to Opus at speech quality "
                 "(a WAV shrinks to a few percent of its size); notes, search, and playback keep "
                 "working. Empty keeps every recording exactly as imported."},
    ]},
    {"title": "Recorder and folders", "fields": [
        {"key": "RECORDER_DIR", "label": "Folder name on the recorder", "type": "text",
         "help": "Only audio directly inside a folder with this name is imported from removable media."},
        {"key": "AUDIO_EXTS", "label": "Audio file types", "type": "text",
         "help": "Comma-separated, without dots."},
        {"key": "WATCH_DIRS", "label": "Extra folders to watch", "type": "text",
         "help": "Colon-separated absolute paths, scanned recursively. Files here are never deleted."},
        {"key": "PURGE_DEVICE", "label": "Delete recordings from the recorder after a verified copy", "type": "bool",
         "help": "Off keeps every source file on the device."},
    ]},
    {"title": "Transcription", "fields": [
        {"key": "WHISPER_MODEL_PROFILE", "label": "Model", "type": "choice",
         "choices": ["fast", "turbo", "accurate", "both"],
         "help": "fast is distil-large-v3 (English). turbo is large-v3-turbo: close to accurate, "
                 "several times quicker, many languages. accurate is large-v3. "
                 "both runs fast and accurate side by side."},
        {"key": "WHISPER_VOCABULARY", "label": "Names and terms you say often", "type": "text",
         "help": "Separated by commas, for example: Marisol Okafor, Elm Street, escrow, HVAC. "
                 "The model then spells them your way. Keep it to a few dozen."},
        {"key": "WHISPER_THREADS", "label": "Processor threads for transcription", "type": "int",
         "help": "Empty uses every thread, which is quickest but can make the machine sluggish. "
                 "Half your processor's threads keeps it responsive."},
        {"key": "WHISPER_LANG", "label": "Language code", "type": "text",
         "help": "For example en. Empty means detect automatically."},
        {"key": "WHISPER_TASK", "label": "Task", "type": "choice",
         "choices": ["transcribe", "translate"],
         "help": "translate turns other languages straight into English."},
        {"key": "WHISPER_DEVICE", "label": "Device", "type": "text", "help": "cpu, or cuda with a compatible setup."},
        {"key": "WHISPER_COMPUTE", "label": "Compute type", "type": "text", "help": "int8 on CPU."},
        {"key": "VAD_ENABLED", "label": "Skip silence (voice activity detection)", "type": "bool"},
        {"key": "VAD_MIN_SILENCE_MS", "label": "Silence threshold (ms)", "type": "int"},
    ]},
    {"title": "AI summaries", "fields": [
        {"key": "SUMMARY_BACKEND", "label": "How summaries are made", "type": "choice",
         "choices": ["", "none", "command", "openai", "openrouter"],
         "help": "command: a tool you already pay for (Codex, Claude Code, Gemini CLI). openai: a local Ollama model. openrouter: pay per use. Empty: OpenRouter if a key is set, otherwise none."},
        {"key": "SUMMARY_COMMAND", "label": "Command (for the command backend)", "type": "text",
         "help": "The prompt arrives on stdin; the reply is read from stdout or from {output_file}. Use full paths."},
        {"key": "SUMMARY_COMMAND_TIMEOUT", "label": "Command timeout (seconds)", "type": "int"},
        {"key": "LLM_BASE_URL", "label": "Server URL (for the openai backend)", "type": "text",
         "help": "Ollama's default is http://127.0.0.1:11434/v1"},
        {"key": "LLM_MODEL", "label": "Model name (for the openai backend)", "type": "text",
         "help": "For example llama3.1:8b, pulled with ollama pull."},
        {"key": "LLM_API_KEY", "label": "Server API key (optional)", "type": "secret"},
        {"key": "OPENROUTER_API_KEY", "label": "OpenRouter API key", "type": "secret"},
        {"key": "OPENROUTER_MODEL", "label": "OpenRouter model", "type": "text"},
        {"key": "SESSION_SUMMARY_MODEL", "label": "Model for session summaries (optional)", "type": "text",
         "help": "Pick a stronger model for whole-session summaries; empty uses the backend's usual model."},
        {"key": "SESSION_SUBJECT", "label": "What your recordings are about", "type": "text",
         "help": "Goes into the summary prompt so the model can fix misheard jargon and names."},
        {"key": "SESSION_TEMPLATE", "label": "Kind of recording to summarize as", "type": "choice",
         "choices": ["", *(name for name in summary_templates() if name != GENERAL)],
         "help": "Each kind has its own summary layout (a phone call, a site visit, a voice memo...). Empty uses the general one. The Sessions page can pick another for one summary."},
        {"key": "FILE_SUMMARY", "label": "Summary at the top of every transcript note", "type": "bool"},
        {"key": "SESSION_SUMMARY", "label": "Summarize sessions automatically", "type": "bool"},
        {"key": "SESSION_PROMPT_FILE", "label": "Custom prompt file (optional)", "type": "path",
         "help": "Must contain {subject}. Empty uses the bundled prompt."},
        {"key": "MAP_WINDOW_CHARS", "label": "Characters per summary window", "type": "int"},
    ]},
    {"title": "Session notes", "fields": [
        {"key": "SESSION_NOTES", "label": "Write session notes", "type": "bool"},
        {"key": "SESSION_GAP_MIN", "label": "Minutes of silence that start a new session", "type": "int"},
        {"key": "SESSION_BACKFILL_DAYS", "label": "Skip automatic summaries for sessions older than (days)", "type": "text",
         "help": "Protects you from summarizing months of history at once. Empty summarizes everything."},
    ]},
    {"title": "Speaker labels", "fields": [
        {"key": "DIARIZATION", "label": "Label speakers (needs the optional install)", "type": "bool"},
        {"key": "HF_TOKEN", "label": "Hugging Face token", "type": "secret"},
        {"key": "DIARIZATION_MODEL", "label": "Diarization model", "type": "text"},
        {"key": "DIARIZATION_MIN_SPEAKERS", "label": "Minimum speakers (optional)", "type": "text"},
        {"key": "DIARIZATION_MAX_SPEAKERS", "label": "Maximum speakers (optional)", "type": "text"},
    ]},
    {"title": "Desktop and panel", "fields": [
        {"key": "HEADLESS", "label": "Progress window", "type": "choice", "choices": ["auto", "0", "1"],
         "help": "auto shows it when a desktop is available, 1 never, 0 always."},
        {"key": "NOTIFY", "label": "Desktop notifications", "type": "choice", "choices": ["auto", "0", "1"]},
        {"key": "PANEL_BIND", "label": "Panel listens on", "type": "text",
         "help": "127.0.0.1 keeps it on this machine. 0.0.0.0 allows other devices on your network (the private link still applies)."},
        {"key": "PANEL_PORT", "label": "Panel port", "type": "int"},
    ]},
]
KNOWN_KEYS = {field["key"] for section in SETTINGS for field in section["fields"]}
# What the pipeline assumes when a key is absent from config.env; the form shows
# these so an untouched field is never written back as an empty value.
DEFAULTS = {
    'VAULT_DIR': '${HOME}/usb-audio-transcriber-data/transcripts',
    'ARCHIVE_DIR': '${HOME}/usb-audio-transcriber-data/archive',
    'QUEUE_DIR': '${HOME}/usb-audio-transcriber-data/queue',
    'STATE_DB': '${HOME}/usb-audio-transcriber-data/state/seen.sqlite',
    'RECORDER_DIR': 'RECORD',
    'AUDIO_EXTS': 'mp3,wav,m4a',
    'WATCH_DIRS': '',
    'PURGE_DEVICE': '0',
    'ARCHIVE_COMPRESS_DAYS': '',
    'WHISPER_MODEL_PROFILE': 'fast',
    'WHISPER_VOCABULARY': '',
    'WHISPER_THREADS': '',
    'WHISPER_LANG': 'en',
    'WHISPER_TASK': 'transcribe',
    'WHISPER_DEVICE': 'cpu',
    'WHISPER_COMPUTE': 'int8',
    'VAD_ENABLED': '1',
    'VAD_MIN_SILENCE_MS': '1200',
    'SUMMARY_BACKEND': '',
    'SUMMARY_COMMAND': '',
    'SUMMARY_COMMAND_TIMEOUT': '900',
    'LLM_BASE_URL': 'http://127.0.0.1:11434/v1',
    'LLM_MODEL': '',
    'LLM_API_KEY': '',
    'OPENROUTER_API_KEY': '',
    'OPENROUTER_MODEL': 'anthropic/claude-haiku-4.5',
    'SESSION_SUMMARY_MODEL': '',
    'SESSION_SUBJECT': '',
    'SESSION_TEMPLATE': '',
    'FILE_SUMMARY': '1',
    'SESSION_SUMMARY': '1',
    'SESSION_PROMPT_FILE': '',
    'MAP_WINDOW_CHARS': '80000',
    'SESSION_NOTES': '1',
    'SESSION_GAP_MIN': '20',
    'SESSION_BACKFILL_DAYS': '7',
    'DIARIZATION': '0',
    'HF_TOKEN': '',
    'DIARIZATION_MODEL': 'pyannote/speaker-diarization-3.1',
    'DIARIZATION_MIN_SPEAKERS': '',
    'DIARIZATION_MAX_SPEAKERS': '',
    'HEADLESS': 'auto',
    'NOTIFY': 'auto',
    'PANEL_BIND': '127.0.0.1',
    'PANEL_PORT': '8765',
}
assert set(DEFAULTS) == KNOWN_KEYS


# --------------------------------------------------------------------------- config

def raw_config(path=None):
    """KEY=value pairs exactly as written, without variable expansion."""
    path = CFG_PATH if path is None else Path(path)
    values = {}
    try:
        lines = lines_of(path.read_text(encoding="utf-8"))
    except OSError:
        return values
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = unquote(value)
    return values


def config_for_form():
    raw = raw_config()
    values = {}
    for key in KNOWN_KEYS:
        value = raw.get(key, DEFAULTS[key])
        values[key] = (SECRET_PLACEHOLDER if value else "") if key in SECRET_KEYS else value
    return {"settings": SETTINGS, "values": values, "path": str(CFG_PATH)}


def save_config(updates):
    """Validate with the doctor, then rewrite only the changed lines. Returns failures."""
    raw = raw_config()
    cleaned = {}
    for key, value in (updates or {}).items():
        if key not in KNOWN_KEYS:
            continue
        value = ("" if value is None else str(value)).strip()
        if has_line_break(value):
            return [f"{key} must not contain a line break"]
        if key in SECRET_KEYS and SECRET_PLACEHOLDER in value:
            # The field shows the placeholder for a saved key; a new key pasted
            # beside it arrives with the placeholder still attached.
            value = value.replace(SECRET_PLACEHOLDER, "").strip()
            if not value:
                continue
        current = raw.get(key, DEFAULTS[key])
        if key in SECRET_KEYS and key not in raw and value == "":
            continue
        if value == current:
            continue  # untouched: never rewrite a default into the file
        cleaned[key] = value
    if not cleaned:
        return []
    trial = CFG_PATH.with_name("config.env.panel-check")
    shutil.copy2(CFG_PATH, trial)
    try:
        setup_module.write_config(trial, cleaned)
        trial_config = load(trial)
        failures = doctor_module.check_config(trial_config)
        # A folder that was just typed must be one the pipeline can use: the
        # doctor fails it, and so would every cycle from then on.
        for key in sorted(set(cleaned) & set(doctor_module.PATH_SETTINGS)):
            value = trial_config.get(key, "").strip()
            parent = doctor_module.writable_parent(value, is_file=key == "STATE_DB") if value else None
            if value and (parent is None or not parent.is_dir()
                          or not os.access(parent, os.W_OK | os.X_OK)):
                failures.append(f"{key}: {value} cannot be created or written "
                                f"(checked {parent or 'no existing parent folder'})")
    finally:
        trial.unlink(missing_ok=True)
    if failures:
        return failures
    setup_module.write_config(CFG_PATH, cleaned)
    return []


# --------------------------------------------------------------------------- state

def systemctl_available():
    return shutil.which("systemctl") is not None


def unit_state(unit):
    if not systemctl_available():
        return None
    state = {}
    for operation in ("is-active", "is-enabled"):
        try:
            result = subprocess.run(["systemctl", "--user", operation, unit],
                                    capture_output=True, text=True, check=False, timeout=10)
            state[operation.split("-")[1]] = result.stdout.strip() or "unknown"
        except (OSError, subprocess.TimeoutExpired):
            state[operation.split("-")[1]] = "unknown"
    return state


def open_db():
    config = load()
    path = Path(config["STATE_DB"])
    if not path.exists():
        return None
    con = sqlite3.connect(path)
    con.row_factory = sqlite3.Row
    return con


def count(con, sql):
    try:
        return con.execute(sql).fetchone()[0]
    except sqlite3.OperationalError:
        return 0


def config_signature(path=None):
    """Changes whenever config.env does: its modification time and size."""
    try:
        status = (CFG_PATH if path is None else Path(path)).stat()
    except OSError:
        return None
    return status.st_mtime_ns, status.st_size


class RecorderWatch:
    """How many recordings sit on a plugged-in recorder, counted in the background.

    Walking mounted drives can take seconds (an external disk full of files), and
    status() is asked every few seconds by every open panel, so the count is
    refreshed at most every `ttl` seconds by one thread and status() only reads
    the last answer (None until the first walk finishes).
    """

    def __init__(self, ttl=30):
        self.ttl = ttl
        self.lock = threading.Lock()
        self.value = None
        self.updated = None
        self.running = False
        self.config_seen = None

    def peek(self):
        with self.lock:
            stale = self.updated is None or time.monotonic() - self.updated > self.ttl
            if stale and not self.running:
                self.running = True
                threading.Thread(target=self._scan, daemon=True).start()
            return self.value

    def _scan(self):
        try:
            import ingest
            # ingest read config.env when it was first imported. When the file
            # has changed since (a Save in Settings, a hand edit), its settings
            # are read again, so the count follows the new recorder folder
            # without a restart of this service.
            seen = config_signature()
            if seen != self.config_seen:
                ingest.configure(load())
                self.config_seen = seen
            value = len(ingest.find_candidates())
        except Exception:  # discovery must never break the panel
            value = None
        with self.lock:
            self.value = value
            self.updated = time.monotonic()
            self.running = False


RECORDER = RecorderWatch()


class ArchiveWatch(RecorderWatch):
    """How much disk the archived audio takes, measured in the background at
    most every five minutes: walking a large archive on every status request
    would be wasteful."""

    def __init__(self, ttl=300):
        super().__init__(ttl)

    def _scan(self):
        try:
            value = archive_usage(load())
        except Exception:  # a size readout must never break the panel
            value = None
        with self.lock:
            self.value = value
            self.updated = time.monotonic()
            self.running = False


def archive_usage(config):
    """{"bytes", "size", "files", "compressed"} for the audio in ARCHIVE_DIR (sidecars are
    text and negligible; they are not counted as recordings)."""
    total = files = compressed = 0
    for path in Path(config["ARCHIVE_DIR"]).rglob("*"):
        if path.suffix.lower() not in AUDIO_TYPES:
            continue
        try:
            if not path.is_file():
                continue
            total += path.stat().st_size
        except OSError:
            continue
        files += 1
        compressed += path.suffix.lower() == ".opus"
    size = next((f"{total / scale:.1f} {unit}" for unit, scale in
                 (("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024)) if total >= scale),
                f"{total} bytes")
    return {"bytes": total, "size": size, "files": files, "compressed": compressed}


ARCHIVE = ArchiveWatch()


def status():
    config = load()
    progress = read_progress()
    queue = Path(config["QUEUE_DIR"])
    exts = {"." + e.strip().lstrip(".").lower()
            for e in config.get("AUDIO_EXTS", "").split(",") if e.strip()} | {".opus"}
    queued = sum(1 for p in queue.iterdir()
                 if p.suffix.lower() in exts and not set_aside(p.resolve())) if queue.is_dir() else 0
    detected = RECORDER.peek()
    con = open_db()
    counts = {"recordings": 0, "sessions": 0, "summarized": 0}
    if con is not None:
        with con:
            counts = {
                "recordings": count(con, "SELECT COUNT(*) FROM seen"),
                "sessions": count(con, "SELECT COUNT(*) FROM sessions"),
                "summarized": count(con, "SELECT COUNT(*) FROM sessions WHERE summarized=1"),
            }
        con.close()
    root = hub_cache_root()
    models = []
    for profile in profiles_for("all"):
        path = cache_path_for(profile, root)
        models.append({"key": profile.key, "model": profile.model_id,
                       "cached": path.exists(),
                       "gib": round(directory_size(path) / 1024 ** 3, 2) if path.exists() else 0})
    try:
        usage = shutil.disk_usage(config["ARCHIVE_DIR"] if Path(config["ARCHIVE_DIR"]).exists() else ROOT)
        disk = {"free_gib": round(usage.free / 1024 ** 3, 1), "total_gib": round(usage.total / 1024 ** 3, 1)}
    except OSError:
        disk = None
    try:
        backend = backend_choice(config)
        ready = backend_from_config(config) is not None
    except Exception as exc:  # a hand-edited SUMMARY_* value must not blank the whole panel
        backend, ready = f"invalid ({exc})", False
    return {
        "version": version(VERSION_FILE),
        "progress": progress,
        "queued": queued,
        "detected": detected,
        "units": {name: unit_state(unit) for name, unit in UNITS.items()},
        "systemd": systemctl_available(),
        "counts": counts,
        "models": models,
        "disk": disk,
        "archive": ARCHIVE.peek(),
        "compress_days": config.get("ARCHIVE_COMPRESS_DAYS", "").strip(),
        "summaries": {"backend": backend, "ready": ready,
                      "subject": config.get("SESSION_SUBJECT", "")},
        # The kinds of recording a summary can be laid out for, and the usual one.
        "templates": [{"name": name, "label": template_label(name)} for name in summary_templates()],
        "template": config.get("SESSION_TEMPLATE", "").strip().lower() or GENERAL,
        # Empty means the single model named by WHISPER_MODEL.
        "profile": config.get("WHISPER_MODEL_PROFILE", "fast").strip()
        or f"custom ({profiles_for_config(config)[-1].model_id})",
        "vault": config["VAULT_DIR"],
        # What "Open" does with a note: Obsidian when the notes folder is in a
        # vault and Obsidian is installed, the desktop's text editor otherwise.
        "notes_open_in": "obsidian" if notify.obsidian_vault(Path(config["VAULT_DIR"]) / "x.md") is not None
        and notify.obsidian_installed() else "editor",
        "config_path": str(CFG_PATH),
        "now": datetime.now().isoformat(timespec="seconds"),
    }


def note_summary_model(note):
    """Read summary_model from a note's front matter without loading the whole file."""
    try:
        with open(note, encoding="utf-8") as handle:
            for _ in range(20):
                line = handle.readline()
                if line.startswith("summary_model:"):
                    return line.split(":", 1)[1].strip()
                if line.strip() == "---" and _ > 0:
                    break
    except OSError:
        pass
    return None


def sessions():
    con = open_db()
    if con is None:
        return []
    rows = []
    try:
        # A database last written by a version before titles has no such column yet.
        titled = "title" in {column[1] for column in con.execute("PRAGMA table_info(sessions)")}
        for row in con.execute(
            f"SELECT id, started_at, ended_at, members, note, summarized, created_at, "
            f"{'title' if titled else 'NULL AS title'} FROM sessions ORDER BY started_at DESC"
        ):
            note = Path(row["note"]) if row["note"] else None
            rows.append({
                "id": row["id"], "started_at": row["started_at"], "ended_at": row["ended_at"],
                "title": row["title"] or None,
                "recordings": len(json.loads(row["members"])),
                "note": str(note) if note else None,
                "note_name": note.stem if note else None,
                "note_exists": bool(note and note.exists()),
                "summarized": bool(row["summarized"]),
                "summary_model": note_summary_model(note) if note and note.exists() else None,
                "created_at": row["created_at"],
            })
    except sqlite3.OperationalError:
        rows = []
    finally:
        con.close()
    return rows


CHECKBOX = re.compile(r"^(\s*[-*+] \[)([ xX])(\] )(.+)$")
TRANSCRIPT_HEADING = "## Combined transcript"


def followups(limit=200):
    """Every checkbox in the recent session notes, above their transcripts:
    the follow-ups a summary listed and any task typed into the note by hand.
    Newest session first."""
    items = []
    for session in sessions()[:limit]:
        if not session["note_exists"]:
            continue
        try:
            lines = Path(session["note"]).read_text(encoding="utf-8").split("\n")
        except (OSError, UnicodeDecodeError):
            continue
        for index, line in enumerate(lines):
            if line.startswith(TRANSCRIPT_HEADING):
                break
            match = CHECKBOX.match(line)
            if match:
                items.append({"note": session["note"], "note_name": session["note_name"],
                              "title": session["title"], "started_at": session["started_at"],
                              "line": index, "text": match.group(4).strip(),
                              "done": match.group(2) != " "})
    return items


def set_followup(note_path, line, text, done):
    """Tick or untick one follow-up in its note, changing that line only. The
    line is found by its text as well as its number, so a note edited since
    the list was made is never changed in the wrong place."""
    target = allowed_path(note_path)
    if target is None or target.is_dir() or not known_note(target):
        raise ValueError("that file is not a session note of this pipeline")
    lines = target.read_text(encoding="utf-8").split("\n")
    text = (text or "").strip()

    # Only above the transcript, as in the list: words that were said aloud
    # and happen to look like a checkbox are never a task.
    last = next((index for index, row in enumerate(lines) if row.startswith(TRANSCRIPT_HEADING)),
                len(lines))

    def is_it(index):
        match = CHECKBOX.match(lines[index])
        return bool(match) and match.group(4).strip() == text

    if not (isinstance(line, int) and 0 <= line < last and is_it(line)):
        same = [index for index in range(last) if is_it(index)]
        if len(same) != 1:
            raise ValueError("the note has changed since this list was made; refresh and try again")
        line = same[0]
    match = CHECKBOX.match(lines[line])
    lines[line] = f"{match.group(1)}{'x' if done else ' '}{match.group(3)}{match.group(4)}"
    temp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    try:
        temp.write_text("\n".join(lines), encoding="utf-8")
        shutil.copymode(target, temp)
        temp.replace(target)
    finally:
        temp.unlink(missing_ok=True)
    return {"ok": True, "line": line, "done": bool(done)}


def recordings(limit=40):
    config = load()
    profiles = profiles_for_config(config)
    profile, comparison = profiles[-1], len(profiles) > 1
    con = open_db()
    if con is None:
        return []
    items = []
    try:
        rows = con.execute(
            "SELECT orig_name, archived_to, imported_at, transcribed FROM seen "
            "ORDER BY imported_at DESC LIMIT ?", (limit,)
        ).fetchall()
    except sqlite3.OperationalError:
        rows = []
    finally:
        con.close()
    for row in rows:
        audio = Path(row["archived_to"] or "")
        layout = completed_layout(audio, profile, comparison) if audio.is_file() else None
        complete = layout is not None
        note = None
        if complete:
            try:
                note = json.loads(artifact_path(audio, profile, ".complete.json", layout)
                                  .read_text(encoding="utf-8")).get("note")
            except (OSError, json.JSONDecodeError):
                note = None
        # Renamed or deleted in the notes app: no link that leads nowhere.
        note_missing = bool(note) and not Path(note).is_file()
        if note_missing:
            note = None
        # Set aside after repeated failures: shown as failed, not as forever waiting.
        failure = None if complete else gave_up(audio)
        items.append({"name": row["orig_name"], "audio": str(audio), "imported_at": row["imported_at"],
                      "complete": complete, "note": note, "note_missing": note_missing,
                      "failed": (failure.get("error") or "failed") if failure else None,
                      "note_name": Path(note).stem if note else None})
    return items


def allowed_path(candidate):
    """Only notes and sidecars under the vault or the archive may be read or opened."""
    config = load()
    try:
        target = Path(candidate).expanduser().resolve()
    except (OSError, RuntimeError):
        return None
    roots = [Path(config["VAULT_DIR"]).resolve(), Path(config["ARCHIVE_DIR"]).resolve()]
    if not any(root == target or root in target.parents for root in roots):
        # After the notes folder is changed, earlier notes still sit in the old
        # one: those the pipeline recorded itself remain readable.
        return target if target.is_file() and known_note(target, config) else None
    if target.is_dir():
        return target
    if target.suffix.lower() not in ALLOWED_NOTE_SUFFIXES or not target.is_file():
        return None
    return target


def missing_note(candidate):
    """Whether the path names a note inside the notes folder that is not there:
    said plainly, where "not a note of this pipeline" reads like a refusal."""
    try:
        target = Path(candidate).expanduser().resolve()
        vault = Path(load()["VAULT_DIR"]).resolve()
    except (OSError, RuntimeError, KeyError):
        return False
    return (target.suffix.lower() == ".md" and vault in target.parents
            and not target.exists())


def known_note(target, config=None):
    """Whether the pipeline wrote this note: a session note in the state database,
    or the note a recording's completion marker names."""
    if target.suffix.lower() != ".md":
        return False
    config = load() if config is None else config
    con = open_db()
    if con is None:
        return False
    try:
        notes = [row[0] for row in con.execute("SELECT note FROM sessions WHERE note IS NOT NULL")]
        audios = [row[0] for row in con.execute(
            "SELECT archived_to FROM seen WHERE archived_to IS NOT NULL")]
    except sqlite3.OperationalError:
        return False
    finally:
        con.close()

    def same(recorded):
        try:
            return Path(recorded).resolve() == target
        except (OSError, RuntimeError):
            return False

    if any(same(note) for note in notes):
        return True
    profiles = profiles_for_config(config)
    profile, comparison = profiles[-1], len(profiles) > 1
    for archived in audios:
        audio = Path(archived)
        layout = completed_layout(audio, profile, comparison)
        if layout is None:
            continue
        try:
            note = json.loads(artifact_path(audio, profile, ".complete.json", layout)
                              .read_text(encoding="utf-8")).get("note")
        except (OSError, json.JSONDecodeError):
            continue
        if note and same(note):
            return True
    return False


def allowed_audio(candidate, config=None):
    """An archived recording that may be played: a real file inside ARCHIVE_DIR
    with an audio extension. Anything else is None."""
    config = load() if config is None else config
    try:
        target = Path(candidate).expanduser().resolve()
        archive = Path(config["ARCHIVE_DIR"]).resolve()
    except (OSError, RuntimeError, KeyError):
        return None
    if archive not in target.parents or target.suffix.lower() not in AUDIO_TYPES:
        return None
    return target if target.is_file() else None


def recording_notes(config=None):
    """{note path: archived audio path} for every finished recording, from the
    completion markers. The front matter of a note names its audio too, but that
    line goes stale when the archive is moved or the audio is compressed."""
    config = load() if config is None else config
    con = open_db()
    if con is None:
        return {}
    try:
        audios = [row[0] for row in con.execute(
            "SELECT archived_to FROM seen WHERE archived_to IS NOT NULL")]
    except sqlite3.OperationalError:
        return {}
    finally:
        con.close()
    profiles = profiles_for_config(config)
    profile, comparison = profiles[-1], len(profiles) > 1
    found = {}
    for archived in audios:
        audio = Path(archived)
        layout = completed_layout(audio, profile, comparison)
        if layout is None:
            continue
        try:
            note = json.loads(artifact_path(audio, profile, ".complete.json", layout)
                              .read_text(encoding="utf-8")).get("note")
        except (OSError, json.JSONDecodeError):
            continue
        if note:
            try:
                found[str(Path(note).resolve())] = str(audio)
            except (OSError, RuntimeError):
                continue
    return found


def front_matter_value(text, key):
    """One value from a note's front matter, or "" when it has none."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return ""
    for line in lines[1:]:
        if line.strip() == "---":
            break
        name, _, value = line.partition(":")
        if name.strip() == key:
            return value.strip()
    return ""


def note_audio(target, text, config=None):
    """What a note can play: {"audio": path or None, "sections": [{"title", "audio"}]}.

    A transcript note has one recording. A session note has one per "### time -
    title" section of its combined transcript, in the order of the session.
    """
    config = load() if config is None else config
    result = {"audio": None, "sections": []}
    kind = front_matter_value(text, "type")
    if kind == "transcript":
        audio = allowed_audio(front_matter_value(text, "audio"), config)
        if audio is None:  # the archive moved, or the audio was compressed since
            audio = allowed_audio(recording_notes(config).get(str(target), ""), config)
        result["audio"] = str(audio) if audio else None
    elif kind == "session":
        con = open_db()
        if con is None:
            return result
        try:
            digests = None
            for members, note in con.execute(
                    "SELECT members, note FROM sessions WHERE note IS NOT NULL").fetchall():
                try:  # compared resolved: the vault may be reached through a symlink
                    if Path(note).resolve() == target:
                        digests = json.loads(members)
                        break
                except (OSError, RuntimeError, ValueError):
                    continue
            if not digests:
                return result
            marks = ",".join("?" * len(digests))
            archived = dict(con.execute(
                f"SELECT sha256, archived_to FROM seen WHERE sha256 IN ({marks})", digests).fetchall())
        except (sqlite3.OperationalError, ValueError):
            return result
        finally:
            con.close()
        titles = {audio: Path(note).stem for note, audio in recording_notes(config).items()}
        for digest in digests:
            stored = archived.get(digest) or ""
            audio = allowed_audio(stored, config)
            # The title sessions.py gave the section: the note's name, or the
            # audio's when the recording has no note. Every recording keeps its
            # place in the list, playable or not, so sections can also be
            # matched by position.
            title = titles.get(stored) or Path(stored).name
            result["sections"].append({"title": title, "audio": str(audio) if audio else None})
    return result


def byte_range(header, size):
    """(first, last) for a Range header on a file of `size` bytes; None for the
    whole file; False when the range cannot be satisfied."""
    if not header:
        return None
    unit, _, spec = header.partition("=")
    if unit.strip().lower() != "bytes" or "," in spec:
        return None  # several ranges at once: answer with the whole file
    first, dash, last = spec.strip().partition("-")
    try:
        if not dash:
            return None
        if first == "":
            length = int(last)
            if length <= 0:
                return False
            return max(0, size - length), size - 1
        start = int(first)
        end = int(last) if last else size - 1
    except ValueError:
        return None
    if start >= size or start < 0 or end < start:
        return False
    return start, min(end, size - 1)


def iso_date(text):
    """A date as YYYY-MM-DD with its zeros, or ValueError: "2026-12-1" passes
    strptime but matches nothing when compared as text."""
    return datetime.strptime(str(text).strip(), "%Y-%m-%d").strftime("%Y-%m-%d")


def search(params):
    words = params.get("q", [""])[0].split()
    if not words:
        return []
    command = [PYTHON, str(BIN / "search.py"), "--json", "--limit", "100"]
    since = params.get("since", [""])[0].strip()
    speaker = params.get("speaker", [""])[0].strip()
    if since:
        try:
            command += ["--since", iso_date(since)]
        except ValueError:
            raise RuntimeError("the date must look like 2026-12-01") from None
    if speaker:
        command += ["--speaker", speaker]
    command += ["--"] + words
    result = subprocess.run(command, capture_output=True, text=True, check=False, timeout=120)
    if result.returncode == 2:
        raise RuntimeError(result.stderr.strip() or "search failed")
    try:
        return json.loads(result.stdout) if result.stdout.strip() else []
    except json.JSONDecodeError:
        return []


def log_tail(lines=200):
    try:
        text = LOG_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.splitlines()[-lines:])


# --------------------------------------------------------------------------- jobs

class Jobs:
    """Background commands started from the panel, with their output kept for the page."""

    KEEP = 50

    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}
        self.commands = {}
        self.counter = 0

    def start(self, kind, params):
        command, label = job_command(kind, params or {})
        with self.lock:
            # A double-click must not run (and pay for) the same thing twice.
            for ident, running in self.commands.items():
                if running == command and self.items[ident]["status"] == "running":
                    return self.items[ident]
            self.counter += 1
            ident = self.counter
            job = {"id": ident, "kind": kind, "label": label, "status": "running",
                   "started": datetime.now().isoformat(timespec="seconds"),
                   "finished": None, "returncode": None, "output": ""}
            self.items[ident] = job
            self.commands[ident] = command
            # The server runs for weeks: keep the newest jobs only.
            for old in sorted(self.items)[:-self.KEEP]:
                if self.items[old]["status"] != "running":
                    del self.items[old]
                    self.commands.pop(old, None)
        threading.Thread(target=self._run, args=(job, command), daemon=True).start()
        return job

    def _run(self, job, command):
        # Output is published line by line so the page shows a long job (a model
        # download, a summary) progressing instead of a bare "Running...".
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, text=True, errors="replace",
                                       cwd=ROOT)
            with process.stdout:
                for line in process.stdout:
                    with self.lock:
                        job["output"] = (job["output"] + line)[-6000:]
            code = process.wait()
        except Exception as exc:  # the page must always learn what happened
            with self.lock:
                job["output"] = (job["output"] + f"{type(exc).__name__}: {exc}")[-6000:]
            code = -1
        with self.lock:
            job["returncode"] = code
            job["status"] = "done" if code == 0 else "failed"
            job["finished"] = datetime.now().isoformat(timespec="seconds")

    def snapshot(self):
        with self.lock:
            return sorted(self.items.values(), key=lambda j: j["id"], reverse=True)[:50]


def script(name):
    return [PYTHON, str(BIN / name)]


def job_command(kind, params):
    """Translate a panel action into the exact command a person could type."""
    backend = params.get("backend") or ""
    if backend and backend not in ("command", "openai", "openrouter"):
        raise ValueError("unknown backend")
    extra = ["--backend", backend] if backend else []
    template = str(params.get("template") or "").strip().lower()
    if template:
        if template not in summary_templates():
            raise ValueError("unknown summary template")
        extra += ["--template", template]
    if kind == "rename":
        ident, title = str(params.get("id") or "").strip(), " ".join(str(params.get("title") or "").split())
        if not ident or not title:
            raise ValueError("a session and a title are needed")
        if len(title) > 120:
            raise ValueError("a title can be at most 120 characters")
        return script("sessions.py") + ["title", "--id", ident, "--set", title], "Rename a session"
    if kind == "summarize":
        ids = [str(i) for i in params.get("ids", []) if str(i).strip()]
        if not ids:
            raise ValueError("choose at least one session")
        command = script("sessions.py") + ["summarize"]
        for ident in ids:
            command += ["--id", ident]
        return command + extra, f"Summarize {len(ids)} session(s)"
    if kind == "retry":
        return script("sessions.py") + ["retry"] + extra, "Summarize sessions without a summary"
    if kind == "rebuild":
        date = iso_date(params.get("date", ""))
        return script("sessions.py") + ["rebuild", "--date", date], f"Rebuild sessions for {date}"
    if kind == "test-backend":
        return script("sessions.py") + ["test-backend"] + extra, "Test the summary backend"
    if kind == "index":
        return script("search.py") + ["--index"], "Refresh the search index"
    if kind == "doctor":
        return script("doctor.py"), "Run the doctor"
    if kind == "compress":
        return script("housekeeping.py") + ["--now"], "Compress old recordings"
    if kind == "retry-failed":
        return script("transcribe.py") + ["--forget-failures"], "Retry failed recordings"
    if kind == "model-cache":
        action, profile = params.get("action"), params.get("profile", "both")
        if action not in ("status", "download", "remove") or profile not in ("fast", "turbo", "accurate", "both"):
            raise ValueError("unknown model cache action")
        return script("model-cache.py") + [action, profile], f"Model cache: {action} {profile}"
    if kind == "cycle":
        if systemctl_available():
            return ["systemctl", "--user", "start", UNITS["service"]], "Run a cycle now"
        return ["bash", str(BIN / "run-cycle.sh")], "Run a cycle now"
    if kind == "timer":
        action = params.get("action")
        if action not in ("pause", "resume") or not systemctl_available():
            raise ValueError("pause and resume need systemd")
        verb = "stop" if action == "pause" else "start"
        return (["systemctl", "--user", verb, UNITS["timer"], UNITS["plug"]],
                "Pause automatic runs" if action == "pause" else "Resume automatic runs")
    raise ValueError(f"unknown job kind {kind}")


JOBS = Jobs()


# --------------------------------------------------------------------------- server

def token():
    TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    if TOKEN_FILE.exists():
        value = TOKEN_FILE.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = secrets.token_urlsafe(24)
    TOKEN_FILE.write_text(value + "\n", encoding="utf-8")
    TOKEN_FILE.chmod(0o600)
    return value


def bind_settings(config=None):
    config = load() if config is None else config
    host = config.get("PANEL_BIND", "").strip() or DEFAULT_BIND
    try:
        port = int(config.get("PANEL_PORT", "").strip() or DEFAULT_PORT)
    except ValueError:
        port = DEFAULT_PORT
    return host, port


class Handler(BaseHTTPRequestHandler):
    server_version = "usb-audio-transcriber-panel"
    # A connection that sends nothing, or stops reading, is dropped after this
    # many seconds. Without it each one held a thread and a file descriptor for
    # ever, and enough of them (no private link needed) stopped the panel.
    timeout = 30

    def log_message(self, format, *args):  # keep the journal quiet
        pass

    # -- helpers
    def send_json(self, payload, status=HTTPStatus.OK):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_audio(self, path):
        """A recording, whole or the byte range the player asked for (seeking)."""
        size = path.stat().st_size
        wanted = byte_range(self.headers.get("Range"), size)
        if wanted is False:
            self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return None
        first, last = wanted or (0, size - 1)
        self.send_response(HTTPStatus.PARTIAL_CONTENT if wanted else HTTPStatus.OK)
        self.send_header("Content-Type", AUDIO_TYPES[path.suffix.lower()])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(max(0, last - first + 1)))
        if wanted:
            self.send_header("Content-Range", f"bytes {first}-{last}/{size}")
        self.send_header("Cache-Control", "private, no-store")
        self.end_headers()
        remaining = last - first + 1
        try:
            with open(path, "rb") as handle:
                handle.seek(first)
                while remaining > 0:
                    chunk = handle.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the player stopped or jumped elsewhere
        except TimeoutError:
            # A paused player stops reading. The rest was promised and not
            # sent, so the connection ends here; the player asks again.
            self.close_connection = True
        return None

    def send_page(self, html, status=HTTPStatus.OK, cookie=None):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy",
                         "default-src 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                         "img-src 'self' data:; connect-src 'self'")
        if cookie:
            self.send_header("Set-Cookie", f"panel_token={cookie}; HttpOnly; SameSite=Strict; Path=/")
        self.end_headers()
        self.wfile.write(body)

    def authorized_token(self, candidate):
        try:
            return secrets.compare_digest(candidate, self.server.token)
        except TypeError:
            return False

    def presented_token(self):
        header = self.headers.get("X-Panel-Token")
        if header:
            return header.strip()
        cookies = self.headers.get("Cookie", "")
        for part in cookies.split(";"):
            name, _, value = part.strip().partition("=")
            if name == "panel_token":
                return value.strip()
        return ""

    def authorized(self):
        presented = self.presented_token()
        try:
            return bool(presented) and secrets.compare_digest(presented, self.server.token)
        except TypeError:  # non-ASCII text cannot be a token
            return False

    def read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return {}
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        except json.JSONDecodeError:
            return {}

    # -- routes
    def do_GET(self):
        url = urlsplit(self.path)
        params = parse_qs(url.query)
        if url.path == "/health":
            return self.send_json({"ok": True})
        if url.path == "/":
            supplied = params.get("token", [""])[0]
            nonce = params.get("nonce", [""])[0]
            if supplied and self.authorized_token(supplied) or nonce and self.server.redeem_nonce(nonce):
                # A page that moves on to "/", not a redirect: after a redirect the
                # browser still counts the request as coming from the site the link
                # was clicked on (webmail, a chat page) and withholds the cookie.
                return self.send_page(ENTER_PAGE, cookie=self.server.token)
            if not self.authorized():
                return self.send_page(LOCKED_PAGE, HTTPStatus.UNAUTHORIZED)
            try:
                page = PAGE.read_text(encoding="utf-8")
            except OSError as exc:
                return self.send_page(f"<p>The panel page is missing: {exc}</p>",
                                      HTTPStatus.INTERNAL_SERVER_ERROR)
            return self.send_page(page)
        if not url.path.startswith("/api/"):
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        if not self.authorized():
            return self.send_json({"error": "unauthorized"}, HTTPStatus.UNAUTHORIZED)
        try:
            if url.path == "/api/status":
                return self.send_json(status())
            if url.path == "/api/sessions":
                return self.send_json(sessions())
            if url.path == "/api/recordings":
                return self.send_json(recordings())
            if url.path == "/api/followups":
                return self.send_json(followups())
            if url.path == "/api/note":
                asked = params.get("path", [""])[0]
                target = allowed_path(asked)
                if target is None or target.is_dir():
                    if missing_note(asked):
                        return self.send_json(
                            {"error": "this note is no longer in the notes folder (renamed or deleted?)"},
                            HTTPStatus.NOT_FOUND)
                    return self.send_json({"error": "that file is not a note of this pipeline"},
                                          HTTPStatus.FORBIDDEN)
                text = target.read_text(encoding="utf-8")
                return self.send_json({"path": str(target), "text": text,
                                       **note_audio(target, text)})
            if url.path == "/api/audio":
                audio = allowed_audio(params.get("path", [""])[0])
                if audio is None:
                    return self.send_json({"error": "that file is not an archived recording"},
                                          HTTPStatus.FORBIDDEN)
                return self.send_audio(audio)
            if url.path == "/api/search":
                return self.send_json(search(params))
            if url.path == "/api/config":
                return self.send_json(config_for_form())
            if url.path == "/api/jobs":
                return self.send_json(JOBS.snapshot())
            if url.path == "/api/log":
                return self.send_json({"text": log_tail(int(params.get("lines", ["200"])[0]))})
            if url.path == "/api/vaults":
                return self.send_json([str(v) for v in setup_module.find_vaults()])
            if url.path == "/api/link":
                # The address this server really listens on, not the one in the
                # settings: a changed setting only applies after a restart.
                host, port = self.server.server_address[:2]
                return self.send_json({"url": panel_url(host, port, for_network=True)})
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            return self.send_json({"error": f"{type(exc).__name__}: {exc}"},
                                  HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self):
        url = urlsplit(self.path)
        if not self.authorized():
            return self.send_json({"error": "unauthorized"}, HTTPStatus.UNAUTHORIZED)
        if self.headers.get("X-Requested-With") != "panel":
            return self.send_json({"error": "missing X-Requested-With"}, HTTPStatus.FORBIDDEN)
        body = self.read_json()
        try:
            if url.path == "/api/config":
                failures = save_config(body.get("values", {}))
                if failures:
                    return self.send_json({"ok": False, "failures": failures}, HTTPStatus.BAD_REQUEST)
                reply = {"ok": True}
                host, port = self.server.server_address[:2]
                wanted = bind_settings()
                if (wanted[0] if wanted[0] != "localhost" else "127.0.0.1", wanted[1]) != (host, port):
                    reply["notice"] = (
                        f"Saved. The panel still listens on {host}:{port}; the new address "
                        f"({wanted[0]}:{wanted[1]}) applies after the panel restarts: log out and "
                        "back in, or run: systemctl --user restart usb-audio-transcriber-panel.service")
                return self.send_json(reply)
            if url.path == "/api/jobs":
                job = JOBS.start(body.get("kind", ""), body.get("params", {}))
                return self.send_json(job, HTTPStatus.ACCEPTED)
            if url.path == "/api/nonce":
                return self.send_json({"nonce": self.server.issue_nonce()})
            if url.path == "/api/followup":
                return self.send_json(set_followup(body.get("note", ""), body.get("line"),
                                                   body.get("text", ""), bool(body.get("done"))))
            if url.path == "/api/open":
                target = allowed_path(body.get("path", ""))
                if target is None:
                    return self.send_json({"error": "not allowed"}, HTTPStatus.FORBIDDEN)
                opener = shutil.which("xdg-open")
                if not opener:
                    return self.send_json({"ok": False, "error": "xdg-open is not available here"})
                subprocess.Popen([opener, notify.open_target(target)], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                 close_fds=True, start_new_session=True)
                return self.send_json({"ok": True})
            return self.send_json({"error": "not found"}, HTTPStatus.NOT_FOUND)
        except ValueError as exc:
            return self.send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            return self.send_json({"error": f"{type(exc).__name__}: {exc}"},
                                  HTTPStatus.INTERNAL_SERVER_ERROR)


ENTER_PAGE = """<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer">
<meta http-equiv="refresh" content="0;url=/"><title>USB Audio Transcriber</title>
<p><a href="/">Open the panel</a></p>"""
LOCKED_PAGE = """<!doctype html><meta charset="utf-8"><title>USB Audio Transcriber</title>
<style>body{font-family:system-ui,sans-serif;max-width:40rem;margin:4rem auto;padding:0 1rem;color:#222}
code{background:#eee;padding:.1rem .3rem;border-radius:.2rem}</style>
<h1>This panel needs its private link</h1>
<p>Open it from the USB Audio Transcriber entry in your app menu, or run
<code>bin/panel.py open</code> from the installation folder. For another device on your
network, <code>bin/panel.py url</code> prints the link.</p>"""


class PanelServer(ThreadingHTTPServer):
    """The HTTP server plus the one-time nonces that open the page in a browser."""

    daemon_threads = True

    def __init__(self, address):
        super().__init__(address, Handler)
        self.token = token()
        self.nonces = {}
        self.nonce_lock = threading.Lock()

    def issue_nonce(self):
        with self.nonce_lock:
            now = time.monotonic()
            self.nonces = {n: t for n, t in self.nonces.items() if t > now}
            nonce = secrets.token_urlsafe(24)
            self.nonces[nonce] = now + NONCE_LIFETIME
        return nonce

    def redeem_nonce(self, nonce):
        with self.nonce_lock:
            expiry = self.nonces.pop(nonce, None)
        return expiry is not None and expiry > time.monotonic()


def make_server(host, port):
    return PanelServer((host, port))


def panel_url(host=None, port=None, for_network=False):
    config_host, config_port = bind_settings()
    host = host or config_host
    port = port or config_port
    if host in ("0.0.0.0", "::") or for_network:
        host = lan_address() if host in ("0.0.0.0", "::", "") else host
    if host in ("0.0.0.0", "::"):
        host = "127.0.0.1"
    return f"http://{host}:{port}/?token={token()}"


def lan_address():
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect(("10.255.255.255", 1))
        return probe.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        probe.close()


def is_up(port, host="127.0.0.1"):
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://{host}:{port}/health", timeout=1) as reply:
            return reply.status == 200
    except Exception:
        return False


def serve(argv):
    host, port = bind_settings()
    try:
        server = make_server(host, port)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        print(f"Port {port} on {host} is already in use by another program. Set PANEL_PORT "
              "in config.env to a free port (for example 8766) and start the panel again.",
              file=sys.stderr)
        return 1
    log(f"Panel listening on http://{host}:{port}/ (private link: panel.py url)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


def app_window_command(url):
    """The command that shows the page as its own browser window, or None without such a browser."""
    for name in APP_WINDOW_BROWSERS:
        found = shutil.which(name)
        if found:
            return [found, f"--app={url}", "--window-size=1180,840",
                    "--class=usb-audio-transcriber"]
    return None


def gui_python():
    """A Python that can import GTK 4 and libadwaita: this one, else the system's."""
    candidates = [PYTHON, "/usr/bin/python3", shutil.which("python3")]
    for candidate in dict.fromkeys(c for c in candidates if c):
        try:
            probe = subprocess.run([candidate, "-c", GI_PROBE], capture_output=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            continue
        if probe.returncode == 0:
            return candidate
    return None


def detached(command):
    subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True)


def launch(command):
    """Become the window: the process the desktop started is then the window's own,
    so the desktop's activation token (the permission to take focus) and its
    launch tracking reach it unchanged."""
    os.execv(command[0], command)


def ensure_server():
    """Start the server if the service is not running; return its base URL."""
    host, port = bind_settings()
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::", "") else host
    if not is_up(port, probe_host):
        detached([PYTHON, str(Path(__file__).resolve()), "serve"])
        for _ in range(50):
            if is_up(port, probe_host):
                break
            time.sleep(0.1)
    return f"http://{probe_host}:{port}/"


def request_nonce(base):
    """A one-time link for the browser, so the private token never appears on a
    command line or in a terminal; None when the server does not offer one."""
    import urllib.request
    request = urllib.request.Request(
        f"{base}api/nonce", data=b"{}", method="POST",
        headers={"X-Panel-Token": token(), "X-Requested-With": "panel",
                 "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=5) as reply:
            return json.loads(reply.read().decode("utf-8")).get("nonce")
    except Exception:
        return None


def open_web(base, tab=False):
    """Show the web page: a browser window where a browser can do that, else a tab."""
    import webbrowser
    nonce = request_nonce(base)
    url = f"{base}?nonce={nonce}" if nonce else f"{base}?token={token()}"
    command = None if tab else app_window_command(url)
    if command:
        detached(command)
    else:
        webbrowser.open(url)
    return 0


def open_panel(argv):
    base = ensure_server()
    if argv.no_browser:
        print(f"{base}?token={token()}")
        return 0
    if argv.browser or argv.web:
        return open_web(base, tab=argv.browser)
    python = gui_python()
    if python is None:
        print("The desktop window needs the GTK bindings (sudo apt install python3-gi "
              "gir1.2-gtk-4.0 gir1.2-adw-1); opening the web page instead.", file=sys.stderr)
        return open_web(base)
    launch([python, str(BIN / "app.py"), "--connect", base, "--token-file", str(TOKEN_FILE)])
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve", help="run the panel server in the foreground")
    opener = sub.add_parser("open", help="start the server if needed and open the panel")
    opener.add_argument("--no-browser", action="store_true", help="only print the link")
    opener.add_argument("--web", action="store_true",
                        help="the web page in a browser window (or tab) instead of the desktop window")
    opener.add_argument("--browser", action="store_true",
                        help="the web page in a plain browser tab")
    sub.add_parser("url", help="print the private link (network address when PANEL_BIND allows it)")
    args = parser.parse_args(argv)
    if args.command == "serve":
        return serve(args)
    if args.command == "open":
        return open_panel(args)
    print(panel_url(for_network=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
