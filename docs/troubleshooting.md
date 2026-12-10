# Troubleshooting

## First checks

```bash
~/.local/share/usb-audio-transcriber/venv/bin/python \
  ~/.local/share/usb-audio-transcriber/bin/doctor.py
usb-audio-transcriber doctor      # pipx install
systemctl --user status usb-audio-transcriber.timer
systemctl --user status usb-audio-transcriber-plug.path
systemctl --user status usb-audio-transcriber.service
journalctl --user-unit=usb-audio-transcriber.service -n 100 --no-pager
journalctl --user-unit=usb-audio-transcriber-plug.service -n 100 --no-pager
```

The doctor exits nonzero for blocking configuration, dependency, or path
problems. Inactive or disabled timer states are warnings so the command remains
useful while the service is intentionally paused.

The application log is:

```text
~/.local/share/usb-audio-transcriber/var/logs/pipeline.log
```

Once it passes about 5 MB it is kept as `pipeline.log.1` (replacing the previous
one) and a new log starts, so it never grows without limit.

## No recordings are detected

- Confirm the device is mounted under `/media/$USER`, `/run/media/$USER`, or `/mnt`.
- Confirm each recording is directly inside a directory matching `RECORDER_DIR` exactly.
- Confirm its extension is listed in `AUDIO_EXTS`.
- For `WATCH_DIRS`, confirm each entry is an absolute path and the folder exists. Hidden files and folders and symlinks are skipped there.
- Files smaller than 4097 bytes are ignored.
- A file whose size changes during the stability check is deferred to a later cycle.
- Check permissions with `namei -l /path/to/recording` without changing them blindly.

## A recording is reported as a duplicate

Deduplication uses SHA-256, not the filename. The same bytes are imported only once even if renamed. Inspect the state database:

```bash
sqlite3 ~/usb-audio-transcriber-data/state/seen.sqlite \
  'select orig_name, archived_to, imported_at, transcribed from seen order by imported_at desc limit 20;'
```

Adjust the path if `STATE_DB` is customized. Deleting database rows can cause re-imports; back up the database before modifying it.

## The timer is active but transcription did not start

```bash
systemctl --user list-timers usb-audio-transcriber.timer
systemctl --user start usb-audio-transcriber.service
journalctl --user-unit=usb-audio-transcriber.service -f
```

A log message saying `cycle already running, skipping` means another cycle holds the lock. Check the service before killing anything. A plug-in triggered cycle (`usb-audio-transcriber-plug.service`) waits up to five minutes for the lock instead of skipping and logs `cycle still running after 300s, skipping` if it gives up.

## Plugging in the recorder does not start a cycle immediately

- Check `systemctl --user status usb-audio-transcriber-plug.path`. It watches `/media/$USER`, `/run/media/$USER`, and `/mnt`; a drive mounted elsewhere is only seen by the timer.
- The trigger starts about five seconds after the mount point appears. The one-minute timer still runs as a fallback, so recordings are never missed, only delayed.

## No progress window appears

- Confirm a graphical user session and `zenity` are available. With `HEADLESS="auto"` the window is skipped when neither `DISPLAY` nor `WAYLAND_DISPLAY` reaches the service; `HEADLESS="1"` skips it always.
- On a machine without a desktop this is expected. See "Run on a headless machine" in the usage guide, and run `loginctl enable-linger "$USER"` so the timer survives logout.
- The window exits quietly when no work becomes active during its startup timeout.
- Inspect `~/.local/share/usb-audio-transcriber/var/state/progress.json` for the most recent phase.
- The service can continue successfully even if the desktop window cannot be shown.

## No notification appears

- Notifications need `notify-send` (package `libnotify-bin` on Debian/Ubuntu) and a graphical session reachable from the service, exactly like the progress window.
- `NOTIFY="0"` or `HEADLESS="1"` disables them.
- Click-to-open needs a `notify-send` that supports `--action` (libnotify 0.8 or newer) and `xdg-open`. Older versions still show the notification without the action.
- A failed run also sends a "Transcription failed" notification; the log has the details.

## Every recording fails with "unexpected keyword argument 'metadata_errors'"

The audio decoding library (`av`, also called PyAV) is newer than the installed
`faster-whisper` supports: version 19 removed an option that faster-whisper
1.2.1 passes, so no file can be decoded. Installations made between late
September 2026 and release 1.2.0 are affected. The doctor reports it as
`FAIL audio decoding`. Updating fixes it (the one-line installer again, or
`usb-audio-transcriber update` for a pipx install), or by hand:

```bash
~/.local/share/usb-audio-transcriber/venv/bin/python -m pip install "av<19"
# pipx install: pipx inject usb-audio-transcriber "av<19"
```

Recordings that failed meanwhile are tried again within a day, or right away
with **Retry failed recordings** on the panel's Tools page.

## A recording could not be transcribed

One unreadable recording (cut off when the battery died, a codec the decoder
rejects) no longer stops the others. It is attempted on three cycles; then it is
set aside, one notification is sent, the panel lists it as **failed**, and its
session note says which recording is missing. The reason is in the log and in
`<recording>.failed.json` next to the archived audio. A set-aside recording is
tried again once a day, and right after an update or reinstall, so a problem
that an update fixes heals by itself. Only a failure to decode or transcribe
counts: a notes folder that is unreachable fails the whole cycle instead and
sets nothing aside. To try now, use **Retry failed recordings** on the panel's Tools page, or:

```bash
~/.local/share/usb-audio-transcriber/venv/bin/python \
  ~/.local/share/usb-audio-transcriber/bin/transcribe.py --forget-failures
```

If the file really is damaged, try repairing it with
`ffmpeg -i broken.wav -c copy repaired.wav` and drop the result into a watched
folder (`WATCH_DIRS`).

## Model download or load fails

```bash
PYTHON=~/.local/share/usb-audio-transcriber/venv/bin/python
APP=~/.local/share/usb-audio-transcriber
$PYTHON $APP/bin/model-cache.py status both
$PYTHON $APP/bin/model-cache.py download fast
```

Check free disk space and network access. For GPU configurations, verify that the selected `WHISPER_DEVICE` and `WHISPER_COMPUTE` are supported by the installed CTranslate2 stack. Switching back to `cpu` / `int8` is the conservative diagnostic baseline.

## The control panel opens in a browser instead of a window

The window needs the GTK bindings for the system's `python3`: on Debian and Ubuntu `sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1`, then open it again. `bin/panel.py open` prints a one-line reason on the terminal when it falls back to the browser, and `bin/app.py --connect URL --token-file PATH` (the command it runs) shows any GTK error directly; add `--verbose` to see every request the window makes.

## The menu or the dock shows a gear instead of the microphone icon

The desktop matches a running window to its menu entry by name, and versions before 1.1.0 installed the entry under a different name than the window's id; and GTK trusts an icon-theme cache (`~/.local/share/icons/hicolor/icon-theme.cache`, left behind by other installers) until the theme folder itself changes, which hid a renamed icon. The installer now names the icon by its full path in the menu entry, bumps the theme folder, and refreshes a cache where one exists. Update, close the window, and open it again from the menu. If the old entry lingers in the menu, `~/.local/share/applications/usb-audio-transcriber.desktop` can be deleted by hand; a stubborn dock is cured by logging out and in.

## Clicking a time in a note does not play the recording

- In the desktop window, playback needs GStreamer: `sudo apt install libgtk-4-media-gstreamer gstreamer1.0-plugins-good`. The window says so when it is missing. An m4a (AAC) recording also needs a decoder those two packages do not bring: `sudo apt install gstreamer1.0-libav`; the window names the missing decoder when that is the cause. The web page (`panel.py open --web`) plays without it.
- The time is a link only where the panel knows the recording: a transcript note, or a section of a session note. A recording whose archived audio was deleted cannot be played.
- A phone's browser may not play a compressed (`.opus`) recording; current Chrome and Firefox do.

## The control panel does not open

- `systemctl --user status usb-audio-transcriber-panel.service` shows whether the server is running; `bin/panel.py open` (`usb-audio-transcriber panel open` with pipx) starts one itself and prints the link.
- "This panel needs its private link" means the browser has no token: open it from the app menu or with `bin/panel.py open` rather than by typing the address.
- If the port is taken, change `PANEL_PORT` in `config.env` and restart the service.
- Buttons that need systemd (run now, pause, resume) are disabled where systemd is not available.

## Search finds nothing

- Run `search.py --index` once; the index is built from the JSON sidecars next to the archived audio, and only completed recordings are indexed.
- Every word must match. Try fewer words, a prefix (`plumb*`), or `--raw` with FTS5 syntax such as `roof OR gutter`.
- The doctor warns when the Python's SQLite lacks FTS5; that is rare and means search is unavailable on that machine.

## A session note is missing or has no summary

- Session notes are written at the end of a cycle, after transcription. `sessions.py list` shows what exists.
- A session whose recordings are still queued waits for the next cycle; the log says `still being transcribed; waiting`.
- Recordings farther apart than `SESSION_GAP_MIN` become separate sessions on purpose. A recording that arrives after its session was written starts a new session; `sessions.py rebuild --date YYYY-MM-DD` regroups the whole day.
- A note without a summary means no key, `SESSION_SUMMARY=0`, or a failed request (the note says which). A failed request (the machine was offline, the service was busy) is tried again automatically: 5 minutes later, then after 15, 45, and 135 more, five attempts in all, and a notification arrives when the summary is added. The summary replaces the line that reported the failure and leaves the rest of the note, including anything you typed, as it is. After that, or to try sooner, run `sessions.py retry` or press Summarize in the panel.

## Speaker labels are missing

- `DIARIZATION=1` needs `./install.sh --with-diarization` and a Hugging Face token whose account accepted the terms of both `pyannote/speaker-diarization-3.1` and `pyannote/segmentation-3.0`. The doctor checks the package and the token; the log line `speaker labelling failed` names the actual error.
- A pipeline that loads as `None` means the model terms were not accepted for that token.
- Labelling is slow on CPU and needs memory on top of the Whisper model; the recording is still transcribed if it fails.

## AI summaries fail

- Run `sessions.py test-backend`. It sends a one-word prompt through the configured backend and prints the reply or the error.
- `command` backend: the command runs through `bash -c` under the background service, whose `PATH` may not include tools installed in your home folder; use the full path (`which codex` in a terminal shows it). The tool must be signed in already; the log line `session summary failed` carries the last line of its error output. Raise `SUMMARY_COMMAND_TIMEOUT` for slow tools.
- `openai` backend: check that the server is running (`ollama list`) and that `LLM_MODEL` names a pulled model.
- Ollama summaries that only cover the end of a long session: Ollama dropped most of the transcript. See "Ollama and long recordings" in [configuration.md](configuration.md).

## OpenRouter summarization fails

Transcription should still be written; the log records the summarization failure. Verify the key, model ID, account availability, and network access. Clear `OPENROUTER_API_KEY` to restore local-only operation.

## A service is stuck or failed

Inspect before restarting:

```bash
systemctl --user status usb-audio-transcriber.service
journalctl --user-unit=usb-audio-transcriber.service -n 200 --no-pager
```

Then, if no healthy transcription is active:

```bash
systemctl --user reset-failed usb-audio-transcriber.service
systemctl --user start usb-audio-transcriber.service
```

Do not delete the queue, archive, or state database as a first response. Preserve them and diagnose the failing recording or configuration.

## Reinstall without losing configuration

Running `./install.sh`, or the one-line installer again, updates deployed
program files and preserves an existing installed `config.env`. The one-line
installer keeps its checkout under `~/.local/share/usb-audio-transcriber/src`. Dependencies are installed into the virtual environment
before deployed files are replaced, so a failed download cannot damage a
working installation. The uninstaller removes deployed code, the virtual
environment, and user units while preserving configuration, runtime state,
archives, transcripts, and model caches. Reinstalling later reuses the preserved
configuration.
