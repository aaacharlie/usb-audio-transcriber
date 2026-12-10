#!/usr/bin/env python3
"""Diagnose USB Audio Transcriber configuration and installation problems."""
import argparse
import importlib.util
import ipaddress
import os
from pathlib import Path
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import wave

sys.path.insert(0, str(Path(__file__).resolve().parent))
from llm import summary_templates
from model_profiles import language_problem, profiles_for_config
from pipeline_config import ROOT, load


PATH_SETTINGS = (
    "ARCHIVE_DIR",
    "QUEUE_DIR",
    "STATE_DB",
    "VAULT_DIR",
)
REQUIRED_SETTINGS = PATH_SETTINGS + ("AUDIO_EXTS",)


def check_config(config):
    """Return configuration failures that prevent the pipeline from running."""
    failures = [
        f"missing setting: {name}"
        for name in REQUIRED_SETTINGS
        if not config.get(name, "").strip()
    ]
    paths = {}
    for name in PATH_SETTINGS:
        value = config.get(name, "").strip()
        if not value:
            continue
        if not Path(value).is_absolute():
            failures.append(f"{name} must be an absolute path")
        paths.setdefault(os.path.normpath(value), []).append(name)
    for names in paths.values():
        if len(names) > 1:
            failures.append(f"{' and '.join(names)} must be distinct paths")
    try:
        profiles_for_config(config)
    except ValueError as exc:
        failures.append(f"invalid WHISPER_MODEL_PROFILE: {exc}")
    for name in ("PURGE_DEVICE", "VAD_ENABLED", "SESSION_NOTES", "SESSION_SUMMARY",
                 "FILE_SUMMARY", "DIARIZATION"):
        if config.get(name, "0").strip() not in {"0", "1"}:
            failures.append(f"{name} must be 0 or 1")
    for name in ("HEADLESS", "NOTIFY"):
        if config.get(name, "auto").strip().lower() not in {"auto", "0", "1"}:
            failures.append(f"{name} must be auto, 0, or 1")
    # An empty value means the default, exactly as bin/transcribe.py treats it.
    task = config.get("WHISPER_TASK", "transcribe").strip() or "transcribe"
    if task not in {"transcribe", "translate"}:
        failures.append("WHISPER_TASK must be transcribe or translate")
    problem = language_problem(config.get("WHISPER_LANG", "en"))
    if problem:
        failures.append(problem)
    for name, default in (
        ("VAD_MIN_SILENCE_MS", "1200"),
        ("MAP_WINDOW_CHARS", "80000"),
        ("SESSION_GAP_MIN", "20"),
        ("SUMMARY_COMMAND_TIMEOUT", "900"),
    ):
        try:
            valid = int(config.get(name, default).strip()) > 0
        except ValueError:
            valid = False
        if not valid:
            failures.append(f"{name} must be a positive integer")
    if ("RECORDER_DIR" in config and not config["RECORDER_DIR"].strip()
            and not config.get("WATCH_DIRS", "").strip()):
        failures.append("RECORDER_DIR is empty and WATCH_DIRS names no folder: nothing would "
                        "ever be imported (the usual recorder folder is RECORD)")
    if config.get("DIARIZATION", "0").strip() == "1" and not config.get("HF_TOKEN", "").strip():
        failures.append(
            "HF_TOKEN is required when DIARIZATION=1 (pyannote models are gated on "
            "Hugging Face)"
        )
    for name in ("DIARIZATION_MIN_SPEAKERS", "DIARIZATION_MAX_SPEAKERS", "WHISPER_THREADS",
                 "ARCHIVE_COMPRESS_DAYS"):
        value = config.get(name, "").strip()
        if value:
            try:
                valid = int(value) > 0
            except ValueError:
                valid = False
            if not valid:
                failures.append(f"{name} must be a positive integer or empty")
    backend = config.get("SUMMARY_BACKEND", "").strip().lower()
    if backend not in {"", "none", "openrouter", "openai", "command"}:
        failures.append("SUMMARY_BACKEND must be none, openrouter, openai, or command")
    if backend == "openrouter" and not config.get("OPENROUTER_API_KEY", "").strip():
        failures.append("SUMMARY_BACKEND=openrouter needs OPENROUTER_API_KEY")
    if backend == "openai":
        if not config.get("LLM_MODEL", "").strip():
            failures.append("SUMMARY_BACKEND=openai needs LLM_MODEL (for example llama3.1:8b)")
        base_url = config.get("LLM_BASE_URL", "http://127.0.0.1:11434/v1").strip()
        if base_url and not base_url.startswith(("http://", "https://")):
            failures.append("LLM_BASE_URL must start with http:// or https://")
    if backend == "command":
        command = config.get("SUMMARY_COMMAND", "").strip()
        if not command:
            failures.append("SUMMARY_BACKEND=command needs SUMMARY_COMMAND")
        else:
            try:
                shlex.split(command)
            except ValueError as exc:
                failures.append(f"SUMMARY_COMMAND has unbalanced quotes ({exc})")
    bind = config.get("PANEL_BIND", "").strip()
    if bind and bind != "localhost":
        try:
            ipaddress.IPv4Address(bind)
        except ValueError:
            failures.append("PANEL_BIND must be an IPv4 address such as 127.0.0.1 or 0.0.0.0")
    port = config.get("PANEL_PORT", "").strip()
    if port:
        try:
            valid = 1 <= int(port) <= 65535
        except ValueError:
            valid = False
        if not valid:
            failures.append("PANEL_PORT must be a number between 1 and 65535")
    backfill = config.get("SESSION_BACKFILL_DAYS", "7").strip()
    if backfill:
        try:
            valid = int(backfill) > 0
        except ValueError:
            valid = False
        if not valid:
            failures.append("SESSION_BACKFILL_DAYS must be a positive integer or empty")
    prompt_file = config.get("SESSION_PROMPT_FILE", "").strip()
    if prompt_file and not Path(prompt_file).expanduser().is_file():
        failures.append(f"SESSION_PROMPT_FILE is not a readable file: {prompt_file}")
    template = config.get("SESSION_TEMPLATE", "").strip().lower()
    if template and template not in summary_templates():
        failures.append(f"SESSION_TEMPLATE={template} names no summary template; there are: "
                        + ", ".join(sorted(summary_templates())))
    for entry in watch_dirs(config):
        if not entry.is_absolute():
            failures.append(f"WATCH_DIRS entry must be an absolute path: {entry}")
        elif any(
            entry == Path(config.get(name, "")).expanduser()
            for name in PATH_SETTINGS if config.get(name, "").strip()
        ):
            failures.append(
                f"WATCH_DIRS entry must not be one of the pipeline's own paths: {entry}"
            )
    return failures


def watch_dirs(config):
    """Expand the optional colon-separated WATCH_DIRS setting."""
    return [
        Path(os.path.expandvars(os.path.expanduser(entry.strip())))
        for entry in config.get("WATCH_DIRS", "").split(":")
        if entry.strip()
    ]


def check_watch_dirs(config):
    """Return warnings for watch folders that are not currently available."""
    return [
        f"WATCH_DIRS folder is not a directory right now: {entry}"
        for entry in watch_dirs(config)
        if entry.is_absolute() and not entry.is_dir()
    ]


def ollama_context_warning(config):
    """Ollama, on a machine without a large graphics card, reads about 4,000
    tokens of a prompt (roughly a quarter of an hour of talk) and drops the
    rest without an error, the instructions at the top first. Summaries are
    sent through its OpenAI-compatible address, which cannot raise that limit
    per request, so the server has to be started with a larger one."""
    if config.get("SUMMARY_BACKEND", "").strip().lower() != "openai":
        return []
    base_url = config.get("LLM_BASE_URL", "").strip() or "http://127.0.0.1:11434/v1"
    if ":11434" not in base_url:
        return []
    return ["summaries through Ollama: by default Ollama reads only about 4,000 tokens of a "
            "prompt and silently drops the rest, so a long session is summarized from its last "
            "minutes only. Start Ollama with OLLAMA_CONTEXT_LENGTH=32000 (see "
            "docs/configuration.md, \"Ollama and long recordings\")"]


def writable_parent(path, is_file=False):
    """Return the nearest existing parent so checks do not create user data."""
    candidate = Path(path).expanduser()
    if is_file:
        candidate = candidate.parent
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return candidate if candidate.exists() else None


def fts5_warning():
    """Transcript search needs an SQLite built with FTS5; most are."""
    try:
        probe = sqlite3.connect(":memory:")
        try:
            probe.execute("CREATE VIRTUAL TABLE probe USING fts5(x)")
        finally:
            probe.close()
    except sqlite3.OperationalError:
        return ("SQLite has no FTS5 support: transcript search (bin/search.py) "
                "is unavailable on this Python")
    return None


def linger_warning(user=None):
    """Explain that user timers stop at logout, which matters on headless machines."""
    if shutil.which("loginctl") is None:
        return None
    user = user or os.environ.get("USER") or ""
    if not user:
        return None
    result = subprocess.run(
        ["loginctl", "show-user", user, "--property=Linger", "--value"],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0 or result.stdout.strip() != "no":
        return None
    return (
        f"lingering is off for {user}: the timer only runs while you are logged in. "
        f"For a headless machine or Raspberry Pi run: loginctl enable-linger {user}"
    )


def decoder_failure():
    """Decode a moment of silence the way a transcription does, and return what
    went wrong, or None.

    The decoding libraries are installed at their newest versions, and a release
    made after this program can break every recording at once (PyAV 19 removed
    an option that faster-whisper 1.2.1 passes). This finds that at install time
    instead of on the first recording.
    """
    try:
        from faster_whisper.audio import decode_audio
    except ModuleNotFoundError as exc:
        if exc.name == "faster_whisper":
            return None  # already reported by the package check
        return f"Python package: faster_whisper cannot be loaded: {exc}"
    except Exception as exc:
        return f"Python package: faster_whisper cannot be loaded: {type(exc).__name__}: {exc}"
    with tempfile.TemporaryDirectory(prefix="doctor-") as directory:
        sample = Path(directory) / "silence.wav"
        with wave.open(str(sample), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(16000)
            handle.writeframes(b"\0\0" * 1600)
        try:
            decode_audio(str(sample))
        except Exception as exc:
            hint = ""
            if "metadata_errors" in str(exc):
                hint = (' The "av" package is too new for this faster-whisper. Fix it with: '
                        f'"{sys.executable}" -m pip install "av<19"')
            return (f"audio decoding: a test recording could not be decoded "
                    f"({type(exc).__name__}: {exc}); no recording can be transcribed.{hint}")
    return None


def compression_problem():
    """Why old recordings could not be compressed on this machine, or None."""
    if shutil.which("ffprobe") is None:
        return ("ARCHIVE_COMPRESS_DAYS is set but ffprobe is missing, so nothing will be "
                "compressed; it comes with ffmpeg: sudo apt install ffmpeg")
    try:
        encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True,
                                  text=True, check=False, timeout=30).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None  # a missing ffmpeg is reported by the command check
    if "libopus" not in encoders:
        return ("ARCHIVE_COMPRESS_DAYS is set but this ffmpeg has no Opus encoder (libopus), "
                "so nothing will be compressed")
    return None


def systemd_state(unit, operation):
    result = subprocess.run(
        ["systemctl", "--user", operation, unit],
        capture_output=True,
        text=True,
        check=False,
    )
    return result.returncode == 0, (result.stdout or result.stderr).strip()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=ROOT / "config.env")
    parser.add_argument(
        "--skip-systemd", action="store_true",
        help="skip user service/timer checks (useful before installation)",
    )
    args = parser.parse_args(argv)
    failures = []
    warnings = []

    try:
        config = load(args.config)
    except OSError as exc:
        failures.append(f"configuration: cannot read {args.config}: {exc}")
        config = {}
    except UnicodeDecodeError as exc:
        failures.append(f"configuration: {args.config} is not valid UTF-8 text "
                        f"(byte {exc.start}); save it as UTF-8")
        config = {}
    else:
        config_failures = check_config(config)
        if config_failures:
            failures.extend(f"configuration: {failure}" for failure in config_failures)
        else:
            print(f"OK  configuration: {args.config}")

    for command in ("ffmpeg", "flock", "tee"):
        location = shutil.which(command)
        if location:
            print(f"OK  command: {command} ({location})")
        else:
            failures.append(f"command: {command} not found")
    for command, purpose in (
        ("zenity", "desktop progress window"),
        ("notify-send", "desktop notifications"),
    ):
        location = shutil.which(command)
        if location:
            print(f"OK  command: {command} ({location})")
        else:
            warnings.append(
                f"command: {command} not found; the {purpose} will be skipped"
            )

    for package in ("faster_whisper", "requests"):
        if importlib.util.find_spec(package) is not None:
            print(f"OK  Python package: {package}")
        else:
            failures.append(f"Python package: {package} not importable")
    task = config.get("WHISPER_TASK", "transcribe").strip() or "transcribe"
    chosen_profile = config.get("WHISPER_MODEL_PROFILE", "").strip()
    if task == "translate" and chosen_profile in ("fast", "both"):
        warnings.append("WHISPER_TASK=translate with the fast profile: distil-large-v3 was trained "
                        "on English only and does not translate; use WHISPER_MODEL_PROFILE=\"accurate\"")
    if task == "translate" and chosen_profile == "turbo":
        warnings.append("WHISPER_TASK=translate with the turbo profile: large-v3-turbo was not "
                        "trained to translate; use WHISPER_MODEL_PROFILE=\"accurate\"")
    if len(config.get("WHISPER_VOCABULARY", "")) > 800:
        warnings.append("WHISPER_VOCABULARY is long: the model reads only about 200 words of "
                        "hints, so the end of the list is ignored; keep the terms that matter most")
    if config.get("ARCHIVE_COMPRESS_DAYS", "").strip():
        problem = compression_problem()
        if problem:
            warnings.append(problem)
    decoding = decoder_failure()
    if decoding:
        failures.append(decoding)
    elif importlib.util.find_spec("faster_whisper") is not None:
        print("OK  audio decoding")
    fts = fts5_warning()
    if fts:
        warnings.append(fts)
    if config.get("DIARIZATION", "0").strip() == "1":
        try:
            found = importlib.util.find_spec("pyannote.audio") is not None
        except (ImportError, ValueError):
            found = False
        if found:
            print("OK  Python package: pyannote.audio")
        else:
            failures.append(
                "Python package: pyannote.audio not importable "
                "(run ./install.sh --with-diarization, or with pipx: "
                "usb-audio-transcriber install --with-diarization)"
            )

    if config:
        warnings.extend(check_watch_dirs(config))
        warnings.extend(ollama_context_warning(config))
        for setting in PATH_SETTINGS:
            value = config.get(setting, "").strip()
            if not value:
                continue
            parent = writable_parent(value, is_file=setting == "STATE_DB")
            if parent is not None and os.access(parent, os.W_OK | os.X_OK):
                print(f"OK  writable path for {setting}: {parent}")
            else:
                failures.append(f"path: no writable parent for {setting}={value}")

    if not args.skip_systemd:
        if shutil.which("systemctl") is None:
            failures.append("command: systemctl not found")
        else:
            for kind, unit in (
                ("timer", "usb-audio-transcriber.timer"),
                ("plug-in trigger", "usb-audio-transcriber-plug.path"),
                ("control panel", "usb-audio-transcriber-panel.service"),
            ):
                for operation in ("is-enabled", "is-active"):
                    ok, detail = systemd_state(unit, operation)
                    if ok:
                        print(f"OK  {kind} {operation}: {detail or 'yes'}")
                    else:
                        warnings.append(
                            f"{kind} {operation}: {detail or 'not available'}"
                        )
            linger = linger_warning()
            if linger:
                warnings.append(linger)

    for warning in warnings:
        print(f"WARN {warning}")
    for failure in failures:
        print(f"FAIL {failure}")
    if failures:
        print(f"Doctor found {len(failures)} blocking problem(s).")
        return 1
    print("Doctor found no blocking problems.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
