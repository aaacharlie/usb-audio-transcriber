#!/usr/bin/env python3
"""Desktop notifications for finished transcripts, with click-to-open."""
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pipeline_config import has_display, load

APP_NAME = "USB Audio Transcriber"
ICON = "audio-input-microphone"
WAIT_TIMEOUT = 30 * 60  # seconds a click-to-open helper may wait for a click
_ACTIONS_SUPPORTED = None


def enabled(config=None, environ=None):
    """Decide whether notifications can and should be sent."""
    config = config or {}
    setting = config.get("NOTIFY", "auto").strip().lower()
    if setting == "0" or config.get("HEADLESS", "auto").strip() == "1":
        return False
    if shutil.which("notify-send") is None:
        return False
    if setting == "1":
        return True
    return has_display(environ)


def supports_actions():
    """notify-send gained --action and --wait in libnotify 0.8 (2022)."""
    global _ACTIONS_SUPPORTED
    if _ACTIONS_SUPPORTED is None:
        try:
            result = subprocess.run(
                ["notify-send", "--help"], capture_output=True, text=True, check=False
            )
            _ACTIONS_SUPPORTED = "--action" in result.stdout
        except OSError:
            _ACTIONS_SUPPORTED = False
    return _ACTIONS_SUPPORTED


def base_command(title, body):
    return ["notify-send", f"--app-name={APP_NAME}", f"--icon={ICON}", title, body]


def detach(command, environ=None):
    """Start a process that outlives the pipeline without inheriting its
    pipes or the run-cycle lock descriptor (close_fds), so a lingering
    notification can neither keep tee open nor block the next cycle.

    Under systemd (INVOCATION_ID is set) the cycle is a oneshot unit whose
    whole process group is killed when it finishes, which would take the
    click-to-open helper with it; systemd-run moves the helper into a scope
    of its own so the click still works minutes later."""
    environ = os.environ if environ is None else environ
    if environ.get("INVOCATION_ID") and shutil.which("systemd-run"):
        command = ["systemd-run", "--user", "--scope", "--quiet", "--collect", *command]
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        start_new_session=True,
    )


def send(title, body, open_path=None, config=None, environ=None):
    """Send a notification. Clicking it opens open_path when the desktop allows."""
    if not enabled(config, environ):
        return False
    if open_path is not None and supports_actions():
        detach([
            sys.executable, str(Path(__file__).resolve()),
            "--wait", "--open", str(open_path), title, body,
        ])
        return True
    detach(base_command(title, body))
    return True


def obsidian_vault(path):
    """The Obsidian vault a note lives in: the nearest folder above it that
    holds Obsidian's own `.obsidian` folder. None outside a vault."""
    try:
        path = Path(path).resolve()
    except (OSError, RuntimeError):
        return None
    for folder in path.parents:
        try:
            if (folder / ".obsidian").is_dir():
                return folder
        except OSError:
            return None
    return None


_OBSIDIAN_INSTALLED = None


def obsidian_installed():
    """Whether this desktop knows what to do with an obsidian:// link (the
    Obsidian package, Flatpak or Snap registers one). Asked once per process."""
    global _OBSIDIAN_INSTALLED
    if _OBSIDIAN_INSTALLED is None:
        try:
            result = subprocess.run(["xdg-mime", "query", "default", "x-scheme-handler/obsidian"],
                                    capture_output=True, text=True, check=False, timeout=5)
            _OBSIDIAN_INSTALLED = bool(result.stdout.strip())
        except (OSError, subprocess.TimeoutExpired):
            _OBSIDIAN_INSTALLED = False
    return _OBSIDIAN_INSTALLED


def open_target(path):
    """What to hand to xdg-open for a note: the note inside Obsidian when it is
    a Markdown file in a vault and Obsidian is installed, so it opens where its
    links and checkboxes work; otherwise the file itself, as before (a text
    editor for a note, the file manager for a folder)."""
    path = Path(path)
    if path.suffix.lower() == ".md" and obsidian_vault(path) is not None and obsidian_installed():
        return "obsidian://open?path=" + quote(str(path.resolve()), safe="")
    return str(path)


def wait_and_open(title, body, open_path):
    """Helper mode: show the notification, wait for a click, then open the path."""
    command = base_command(title, body) + ["--action=default=Open", "--wait"]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, check=False, timeout=WAIT_TIMEOUT
        )
    except (OSError, subprocess.TimeoutExpired):
        return 0
    if result.stdout.strip() == "default" and open_path is not None:
        opener = shutil.which("xdg-open")
        if opener:
            detach([opener, open_target(open_path)])
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wait", action="store_true",
                        help="helper mode: wait for a click, then open --open")
    parser.add_argument("--open", type=Path, help="file or folder to open on click")
    parser.add_argument("title")
    parser.add_argument("body")
    args = parser.parse_args(argv)
    if args.wait:
        return wait_and_open(args.title, args.body, args.open)
    try:
        config = load()
    except OSError:
        config = {}
    send(args.title, args.body, args.open, config)
    return 0


if __name__ == "__main__":
    sys.exit(main())
