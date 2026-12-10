#!/usr/bin/env python3
"""Put a failed step of the cycle on record. run-cycle.sh calls this when the
import, the session notes or the search index ends with an error.

The transcriber reports its own failures. These steps used to leave only a
traceback in the log: nothing was imported or no note was written, every
minute, and neither the desktop nor the control panel said so. This writes the
failure into the progress state the panel shows and sends one notification,
repeated every six hours for as long as the failure lasts.

    report-failure.py STEP EXIT_CODE [FILE_WITH_THE_STEPS_ERROR_OUTPUT]
"""
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify
from pipeline_config import ROOT, load, write_progress

STATE = ROOT / "var" / "state" / "step-failure.json"
REMINDER_SECONDS = 6 * 60 * 60
# The last line of a Python traceback: "ValueError: ...", "sqlite3.OperationalError: ...".
ERROR_LINE = re.compile(r"^(?:[\w.]+\.)?\w*(?:Error|Exception|Exit|Interrupt|Warning)\b.*")


def reason(error_file, code):
    """Why the step failed, as one line: the error it printed last."""
    try:
        lines = Path(error_file).read_text(encoding="utf-8", errors="replace").splitlines()
    except (OSError, TypeError):
        lines = []
    for line in reversed(lines):
        if ERROR_LINE.match(line.strip()):
            # A temporary file's name holds a process number, new every minute.
            return re.sub(r"\.\d+\.tmp\b", ".tmp", " ".join(line.split()))[:300]
    return f"exit code {code}"


def is_news(signature, previous, now):
    """Announced once, then every six hours while it lasts (the cycle runs every minute)."""
    if previous.get("failure") != signature:
        return True
    try:
        told = datetime.fromisoformat(previous.get("notified_at", ""))
    except (TypeError, ValueError):
        return True
    return (now - told).total_seconds() >= REMINDER_SECONDS


def record(step, code, error_file=None, now=None):
    now = now or datetime.now()
    why = reason(error_file, code)
    signature = f"{step}: {why}"
    try:
        previous = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        previous = {}
    told = previous.get("notified_at") if isinstance(previous, dict) else None
    news = is_news(signature, previous if isinstance(previous, dict) else {}, now)
    if news:
        try:
            config = load()
        except Exception:  # the settings file may be the very thing that is broken
            config = {}
        notify.send(f"{step} failed", f"{why[:120]} (details in var/logs/pipeline.log)", config=config)
        told = now.isoformat(timespec="seconds")
    try:
        STATE.parent.mkdir(parents=True, exist_ok=True)
        temp = STATE.with_name(f".{STATE.name}.{os.getpid()}.tmp")
        temp.write_text(json.dumps({"failure": signature, "notified_at": told}), encoding="utf-8")
        temp.replace(STATE)
        write_progress(active=False, phase=f"{step} failed", error=why.split(":")[0], failure=signature)
    except OSError:
        pass  # a full disk must not turn the report itself into a second failure
    return news


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) < 2:
        print(__doc__)
        return 2
    record(argv[0], argv[1], argv[2] if len(argv) > 2 else None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
