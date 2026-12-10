#!/usr/bin/env python3
"""Show Linux desktop progress for the current USB audio transcription."""
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pipeline_config import has_display, load, read_progress


POLL_SECONDS = 1
STARTUP_TIMEOUT = 8
STALE_TIMEOUT = 20 * 60
# Phases that legitimately say nothing for a long time: the first model
# download, and speaker labelling of a long recording on a processor.
QUIET_PHASES = ("Loading", "Labelling")
QUIET_TIMEOUT = 3 * 60 * 60


def stale_after(state):
    """Seconds without a progress update after which the window gives up."""
    phase = str(state.get("phase") or "")
    return QUIET_TIMEOUT if phase.startswith(QUIET_PHASES) else STALE_TIMEOUT


def format_eta(seconds):
    if seconds is None:
        return "Estimating time remaining…"
    minutes, seconds = divmod(max(0, int(seconds)), 60)
    if minutes:
        return f"About {minutes}m {seconds:02d}s remaining"
    return f"About {seconds}s remaining"


def message(state):
    phase = state.get("phase", "Starting")
    detected = state.get("detected_files", 0)
    imported = state.get("imported_files", 0)
    total = state.get("total_files", 0)
    completed = state.get("files_completed", 0)
    current = state.get("current_file")
    lines = [phase]
    if detected:
        # Not "USB": a watched folder (phone memos) is counted here as well.
        lines.append(f"Found: {detected} audio file(s); {imported} new")
    if total:
        lines.append(f"Files: {completed}/{total} complete")
    if current:
        lines.append(f"Current: {current}")
    if state.get("active") and phase.startswith("Transcribing"):
        lines.append(format_eta(state.get("eta_seconds")))
    # zenity reads its stdin line by line: a "#" line is the new text and a
    # bare number the percentage, so the message must stay on one line.
    return "   |   ".join(lines)


def worth_opening(state):
    """Whether there is progress to show.

    Normally that is as soon as work is queued. While the last cycle is on
    record as failed, the queue alone is not enough: the same failure would
    open this window for a few seconds every minute for as long as it lasts.
    Then the window waits until a recording is really being transcribed.
    """
    if not state.get("active"):
        return False
    if state.get("failure"):
        return str(state.get("phase") or "").startswith(("Transcribing", "Labelling"))
    return True


def still_trying(state):
    """After a failure: the transcriber is loading its model again, which can
    take minutes (a download), so the window keeps waiting for it."""
    return bool(state.get("active") and state.get("failure")
                and str(state.get("phase") or "").startswith("Loading"))


def desktop_available(config=None, environ=None):
    """Decide whether a progress window can and should be shown at all."""
    headless = (config or {}).get("HEADLESS", "auto").strip().lower()
    if headless == "1":
        return False
    if shutil.which("zenity") is None:
        return False
    if headless == "0":
        return True
    return has_display(environ)


def main():
    try:
        config = load()
    except OSError:
        config = {}
    if not desktop_available(config):
        return 0
    started = time.monotonic()
    state = read_progress()
    while not worth_opening(state):
        waited = time.monotonic() - started
        # After a failed cycle the next one may be downloading a model for
        # longer than any short wait: as patient as a quiet phase is allowed to be.
        if waited >= (QUIET_TIMEOUT if still_trying(state) else STARTUP_TIMEOUT):
            return 0
        time.sleep(POLL_SECONDS)
        state = read_progress()

    zenity = subprocess.Popen(
        ["zenity", "--progress", "--title=USB Audio Transcription",
         "--text=Starting…", "--percentage=0", "--no-cancel"],
        stdin=subprocess.PIPE, text=True,
    )
    last_update = time.monotonic()
    last_marker = None
    try:
        while zenity.poll() is None:
            state = read_progress()
            marker = state.get("updated_at")
            if marker != last_marker:
                last_marker = marker
                last_update = time.monotonic()
            percent = int(state.get("current_percent") or 0)
            total = int(state.get("total_files") or 0)
            completed = int(state.get("files_completed") or 0)
            if total:
                percent = int(((completed + percent / 100) / total) * 100)
            zenity.stdin.write(f"{min(100, percent)}\n#{message(state)}\n")
            zenity.stdin.flush()
            if not state.get("active"):
                time.sleep(4)
                break
            if time.monotonic() - last_update > stale_after(state):
                break
            time.sleep(POLL_SECONDS)
    except (BrokenPipeError, OSError):
        pass
    finally:
        if zenity.poll() is None:
            zenity.terminate()
        try:
            zenity.wait(timeout=2)
        except subprocess.TimeoutExpired:
            zenity.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
