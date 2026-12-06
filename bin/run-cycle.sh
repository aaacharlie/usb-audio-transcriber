#!/usr/bin/env bash
set -euo pipefail
# ROOT holds config.env and var/. With install.sh the program lives there too
# (bin/ and venv/); a pipx install passes its own interpreter and bin/ folder.
ROOT="${USB_AUDIO_TRANSCRIBER_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)}"
BIN="${USB_AUDIO_TRANSCRIBER_BIN:-$ROOT/bin}"
PYTHON="${USB_AUDIO_TRANSCRIBER_PYTHON:-$ROOT/venv/bin/python}"
LOCK_WAIT="${USB_AUDIO_TRANSCRIBER_LOCK_WAIT:-300}"
export USB_AUDIO_TRANSCRIBER_ROOT="$ROOT"
# Tells sessions.py it runs inside a cycle: it then skips its step quietly, and
# leaves it to the next cycle, when a panel job is busy with the session notes.
export USB_AUDIO_TRANSCRIBER_IN_CYCLE=1
mkdir -p "$ROOT/var/logs" "$ROOT/var/state"
exec 9>"$ROOT/var/state/cycle.lock"
if [ "${1:-}" = "--wait" ]; then
  # A plug-in trigger waits for a running cycle instead of skipping, so the
  # recordings that were just mounted are picked up by this run.
  flock -w "$LOCK_WAIT" 9 || { echo "cycle still running after ${LOCK_WAIT}s, skipping"; exit 0; }
else
  flock -n 9 || { echo "cycle already running, skipping"; exit 0; }
fi
# The timer runs this every minute, so the log grows by a few lines a minute for
# as long as the machine is on. Past the limit the log is kept as pipeline.log.1
# (replacing the previous one) and a new one starts.
LOG="$ROOT/var/logs/pipeline.log"
LOG_MAX_BYTES="${USB_AUDIO_TRANSCRIBER_LOG_MAX_BYTES:-5000000}"
if [ -f "$LOG" ] && [ "$(stat -c %s "$LOG" 2>/dev/null || echo 0)" -gt "$LOG_MAX_BYTES" ]; then
  mv -f "$LOG" "$LOG.1"
fi
{
  "$PYTHON" "$BIN/ingest.py"
  "$PYTHON" "$BIN/progress-popup.py" \
    >>"$LOG" 2>&1 9>&- &
  "$PYTHON" "$BIN/transcribe.py"
  "$PYTHON" "$BIN/sessions.py"
  "$PYTHON" "$BIN/search.py" --index
  # Compresses old recordings when ARCHIVE_COMPRESS_DAYS is set; a failure
  # here must never fail a cycle that already did its work.
  "$PYTHON" "$BIN/housekeeping.py" || echo "housekeeping failed (exit $?)"
} 2>&1 | tee -a "$LOG"
