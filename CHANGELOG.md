# Changelog

All notable changes to this project are documented here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [1.3.1] - 2026-12-09

Two entries from the review backlog (#26) that turned out to share one cause: `config.env` was read once, when each script was loaded. Thanks to @hamids-ai-automations, who diagnosed the shared cause, proposed the `configure()` approach used here, and pointed out that the unprotected fixes below were worth pinning first.

### Fixed

- The control panel's count of recordings on the recorder kept using the recorder folder and file types it started with, so a change in Settings showed nothing until the panel service was restarted. The count now notices that `config.env` changed and reads it again (`ingest.configure()`). A file that cannot be read gives no count and keeps the previous settings until it is repaired.
- A setting the transcriber could not understand (a hand-edited `VAD_MIN_SILENCE_MS="twelve"`, an unknown `SUMMARY_BACKEND`, a missing `config.env`) stopped it while it was being loaded: no notification, and the progress state stayed "active". It is now reported like any other failed cycle, with one "Transcription failed" notification and the reason in the panel, and a repaired file is picked up by the next cycle. `transcribe.py --redo` and `--forget-failures` report it too.
- While a cycle keeps failing, the progress window no longer opens for a few seconds every minute. It waits until a recording is really being transcribed again, including through a long model load once the cause is fixed.

### Tests

- Six September fixes could be undone without any test failing; each now has a test that fails when it is undone (hidden and non-UTF-8 file names on the recorder, the spellings of `AUDIO_EXTS`, transcripts finished under the other model-profile naming, escaped quotes read by the panel, the per-writer progress file name, the one-line progress text). The new behaviour above is covered the same way: eleven deliberate reverts, eleven failures.

## [1.3.0] - 2026-12-06

Five features for daily use, and one more fix found while testing them.

### Added

- **A third model, `turbo`** (`WHISPER_MODEL_PROFILE="turbo"`, Whisper large-v3-turbo): close to `accurate` in quality at several times its speed, understands many languages, about 1.5 GiB. It appears in Settings, on Home, in the model cache tool (`model-cache.py ... turbo`, and `all` for every model) and in the benchmark. `both` still compares `fast` with `accurate`. The doctor warns that it does not translate.
- **Your own vocabulary** (`WHISPER_VOCABULARY`): names and terms you say often, separated by commas, given to the model as a hint for every part of a recording so it spells them your way.
- **A cap on processor use** (`WHISPER_THREADS`): the number of threads transcription may use. Empty still means all of them.
- **Play a recording from a transcript line.** In a note opened in the control panel, the time at the start of each line is a link that plays the recording from that moment; a session note plays the right recording for each section. Works in the desktop window (GStreamer) and on the web page, including from a phone. The panel serves audio with seeking, to a holder of the private link only, and only from the archive.
- **Archive housekeeping** (`ARCHIVE_COMPRESS_DAYS`, `bin/housekeeping.py`): transcribed recordings older than the set age are converted to Opus at speech quality (a WAV shrinks to a few percent of its size) and the original removed, a little each hour, or at once with **Compress old recordings** on the Tools page. Transcript files follow the audio to its new name, the note's `audio:` line is updated, and search, session notes, playback, and `--redo` keep working. The original goes only after the copy exists, has the same length, and is flushed to disk; an interrupted run is finished by the next. Home shows the archive's size. Off unless an age is set.

### Fixed

- **Removing a model freed almost no disk space on a current installation.** Recent versions of the Hugging Face library keep large model files in a store shared by all models, and `model-cache.py remove` (the Remove button) deleted only the model's own folder of links. The library is now asked to delete the model, which removes the shared files too.

## [1.2.0] - 2026-12-06

A review after three months without changes: a dependency released in the meantime broke every new installation, and several things that only show up in daily use are fixed.

### Fixed

- **New installations could not transcribe anything.** PyAV 19 (released 2026-09-29) removed an option that faster-whisper 1.2.1 passes when it opens a file, so every recording failed with `open() got an unexpected keyword argument 'metadata_errors'` on any installation made since then, including `pipx install usb-audio-transcriber`. The package and `requirements.txt` now require `av<19`; re-running the installer or `usb-audio-transcriber update` repairs an affected installation.
- One recording that cannot be decoded (cut off by a dead battery, an unknown codec) no longer stops every recording queued behind it and no longer fails the cycle every minute. The others are transcribed; the bad one is attempted three times, then set aside with a single notification, listed as failed in the panel, named in its session note, and tried again once a day, or right after the next update. Only a failure to decode or transcribe counts against a recording: an unreachable notes folder or a full disk still fails the cycle, sets nothing aside, and is tried again a minute later.
- A cycle that fails for a reason that is not one recording's (the model cannot be downloaded, the disk is full) sends its notification once, then every six hours, instead of every minute.
- Recordings left on the recorder, or in a watched folder, were read in full and waited on for three seconds each, on every one-minute cycle: a recorder holding a hundred files made each cycle take five minutes. Files already imported and transcribed are now recognised by path, size, and modification time without being read, and new files share one three-second wait. Purging is unchanged: a file is deleted from the recorder only after a fresh checksum of both copies.
- Every cycle re-read the transcript of every recording ever made to look for new sessions; recordings already in a session note are now skipped before any file is opened, and the transcription libraries are loaded only when the queue has work.
- `pipeline.log` grew without limit (a few lines every minute, for as long as the machine is on). Past about 5 MB it is kept as `pipeline.log.1` and a new log starts.
- Summary errors from an HTTP backend say what the server said ("model not found", "insufficient credits") and a refused request (4xx) is no longer sent three times; busy and failing servers (429, 5xx) are still retried.
- A session summary that failed because the machine was offline or the service was busy stayed missing until someone ran `sessions.py retry`. It is now tried again automatically (after 5, 15, 45, and 135 minutes; five attempts in all), and a notification arrives when the summary is added. The summary replaces the one line that reported the failure, so anything typed into the note meanwhile is kept, and a note whose failure line was removed is never touched.
- A session with no transcribed speech is not sent to the summary model.
- `sessions.py rebuild --date` on a day older than `SESSION_BACKFILL_DAYS` deleted the summarized notes and wrote new ones without a summary; rebuilt sessions are now summarized again.
- A long recording still waiting to be transcribed no longer splits its session in two: a recording of unknown length stays with the recordings before it until it is done.
- A recording under a symlinked `ARCHIVE_DIR` was never marked as transcribed, so it was queued again on every cycle.
- A note written just before a failed completion marker is removed, so the next attempt does not leave a second copy in the vault.
- The panel's waiting count accepts `AUDIO_EXTS` written with dots; the drive that purging skips is named by its mount point in the log; the progress window stays open through a long silent phase (first model download, speaker labelling).
- The doctor rejects an empty `RECORDER_DIR` when no watched folder is set, names a `config.env` that is not UTF-8 instead of crashing, and warns that `WHISPER_TASK=translate` does nothing with the English-only fast model.
- A test that passed only on machines without `ffmpeg` (every CI runner, no real installation) now passes everywhere, and the installer tests no longer start the setup wizard when run from a terminal.

Found by three independent reviews of the panel, the installers, and the September fixes (every item reproduced, or traced through the source where it needs real hardware):

- The one-minute timer never ran in a login session that began more than two minutes after boot: with `OnBootSec=` and `Persistent=true` systemd left it "elapsed" with no next run, so only plugging in the recorder started a cycle and watched folders were never polled. The timer now counts from the start of the user's session (`OnStartupSec=`), and installing restarts a running timer so the new unit applies. Not reproducible in a container; `systemctl --user list-timers usb-audio-transcriber.timer` shows the next run.
- Summarize, Retry, and Rebuild pressed in the panel during a transcription waited five minutes and then failed, because the September fix made them take the lock a cycle holds for the whole transcription. Session notes now have their own lock: a panel job runs at once, two session runs still never overlap, and a missing summary backend is reported immediately.
- A summary that failed was shown in the panel as "done": `sessions.py summarize` and `retry` now exit with status 1 when a summary did not succeed.
- `sessions.py rebuild` no longer deletes notes that carry summaries when no summary backend is usable to write them again.
- With `PURGE_DEVICE=1`, recordings on an SD card in the computer's own card slot were imported but never purged (the kernel does not mark those slots removable); the card's type now decides. Leftover-copy cleanup only removes files named like this program's own partial copies.
- A setting pasted with a Unicode line separator (common in text copied from a web page) was cut in two, and the second half could set another setting; `config.env` is now split at real line ends only and such a value is refused. A new API key pasted beside the dots of a saved one is stored without the dots.
- Panel and window: the recordings and sessions lists follow the pipeline instead of showing what was true when the window opened; saving settings writes only the fields changed in that window, so a form left open no longer reverts changes made elsewhere; a double-click runs a job once; notes stay readable after the notes folder is changed; a date typed as `2026-12-1` is understood; the private link works when clicked on a web page (webmail, a chat); the link on the Tools page names the address the panel really listens on, and saving a new address says that a restart applies it; the server keeps only its newest fifty jobs. Window only: the jump to "Latest action" lands correctly on a scrolled page, and search hits no longer show `&apos;`.
- Running the old copy's `uninstall.sh` after switching to the pipx package removed the pipx command's units and menu entry (and the reverse); each uninstaller now leaves the other layout's units alone. A custom data root given once with `--root` is remembered by later `install` and `update` runs, and a relative one is made absolute.
- CI runs on Python 3.14 as well as 3.12 and uses current versions of the GitHub actions.

### Added

- The doctor decodes a moment of silence the way a transcription does (`OK  audio decoding`), so a decoding library that no longer fits is found at install time, with the command that fixes it.
- `transcribe.py --redo NAME` queues an archived recording for a fresh transcription (`*` and `?` allowed, so a date prefix redoes a day), which is what the documentation used to promise for deleting a `.complete.json` by hand.
- `transcribe.py --forget-failures`, and **Retry failed recordings** on the panel's Tools page, try set-aside recordings on the next cycle instead of the next day.

### Fixed in September, first released here

Findings of the 2026-09-08 bug hunt (eleven reviewing agents, every finding reproduced or traced before it was fixed); the rest are tracked in issue #26.

- pipx install: the session-summary prompt and the panel's web page were looked up in the data folder instead of the program's, so every AI summary failed and the web page crashed (`bin/sessions.py`, `bin/panel.py` now use `ASSETS`).
- `config.env` values that contain a double quote (the Gemini command recipe, a subject with a quoted title) now survive saving and loading: the wizard and the panel write `\"` for a quote and `\\` for a backslash, and `load()` reads them back; a value with a line break is refused instead of becoming extra settings. The doctor reports a summary command with unbalanced quotes and a `PANEL_BIND` that is not an IPv4 address.
- Switching the model profile to or from `both` no longer makes earlier transcripts vanish from search or block their session notes: completeness is checked under both naming layouts.
- A Summarize, Retry, or Rebuild run that produces no summary (no usable backend, failure) keeps the existing note; summarizing with a backend that is not set up stops with a message and exit 1 instead of erasing summaries.
- `PURGE_DEVICE=1` purges only from removable drives; a backup disk or a symlink under `/mnt` is imported but never deleted from. Symlinked mount points are not scanned.
- A copy interrupted by an unplug, an I/O error, or a full disk leaves nothing behind (copies go to a temporary name and are renamed after verification), the cycle continues with the next file, and leftover partial copies are swept at the start of a cycle.
- A file name that is not valid UTF-8 (a zip of memos made on Windows) is skipped with a message instead of crashing every cycle; hidden `._name.wav` shadow files are ignored; `AUDIO_EXTS` accepts dots and spaces the same way everywhere.
- `sessions.py` takes the cycle lock when started from the panel or a terminal (and waits for a running cycle), so a Rebuild or Summarize overlapping the timer no longer writes duplicate notes or pays for a summary twice.
- `install.sh` refuses to run from a clone placed at the install folder (it would delete its own files); `uninstall.sh` leaves a clone's files alone and no longer stops when the user bus is unavailable.
- The panel's private token no longer appears on the browser's command line or in the journal: the web page opens through a one-time link, and the long-lived link is printed only on request.
- Desktop window: names and paths containing `&` or `<` render (Pango markup is escaped), the second note viewed is formatted, `--verbose` no longer prints API keys, a failed jobs poll is retried, and folding a job row is respected while a job runs. Web page: wikilinks with `&` resolve, the backend picker follows the configured backend.
- `search.py` waits for a busy database instead of failing, and rejects a `--since` that is not a date; words starting with a dash no longer act as options from the panel. The panel refuses a non-ASCII token and a bad `Content-Length` cleanly and shows its status even with an invalid `SUMMARY_*` value.
- The click-to-open notification helper survives the end of the cycle unit (its own systemd scope); the progress window shows its whole message; the wizard's vault search survives an unreadable folder; a duplicated key in `config.env` is written once; a custom data root given to `usb-audio-transcriber install` is baked into the units and the menu entry; `MAP_WINDOW_CHARS=0` no longer hangs; `HUGGINGFACE_HUB_CACHE` is honoured; the release notes never take a pre-release section for the final version; the sdist carries the release-notes script its tests need.

## [1.1.0] - 2026-09-06

The control panel becomes a real desktop window, summaries can use a tool you already pay for, and the program is a pipx package.

### Added

- The control panel is a desktop window: `bin/app.py`, a native GTK 4 / libadwaita app with the same pages as the web panel (home, sessions, recordings, search, settings, tools), talking to the panel server's local API. The app-menu entry and `panel.py open` start it when the GTK bindings are installed (`python3-gi gir1.2-gtk-4.0 gir1.2-adw-1`) and fall back to the web page otherwise; `--page` opens on a given page, `--web` and `--browser` choose the web page. `GET /api/link` returns the private link for another device.
- pipx and PyPI packaging (#10): `pyproject.toml` builds a wheel whose `usb-audio-transcriber` command wraps every script (`install`, `uninstall`, `update`, `cycle`, `panel`, `doctor`, `setup`, `sessions`, `search`, `model-cache`, `benchmark`, `paths`). `usb-audio-transcriber install` writes the same units and menu entry as `install.sh`, against the same `~/.local/share/usb-audio-transcriber/config.env`, so the two install paths are interchangeable. The version is the git tag, CI installs the built wheel with pipx, and the Release workflow gains a PyPI `publish` job that runs once trusted publishing is configured. `USB_AUDIO_TRANSCRIBER_ROOT` moves the data folder; `install.sh` and `bootstrap.sh` are unchanged for users.
- The control panel (`bin/panel.py`, an app-menu entry, and `usb-audio-transcriber-panel.service`): a token-protected local web app with the pipeline's state, sessions with a Summarize button and backend picker, recordings, search, every setting as a validated form (with "Find my Obsidian vault"), and tools for the doctor, search index, model cache, session rebuilds, and the log. `sessions.py summarize --id` and `--backend` back its actions from the terminal. Every button shows its result, streamed while it runs, in an Activity box on the page where it was pressed, and the panel opens as its own window when Chrome, Chromium, Brave, or Edge is installed (`panel.py open --browser` forces a tab).
- Summary backends (`SUMMARY_BACKEND`): summaries can now come from a command-line AI tool you already pay for (`command`: Codex, Claude Code, Gemini CLI, your own agent), any OpenAI-compatible server such as a local Ollama (`openai`), or OpenRouter (`openrouter`). The setup wizard asks which, `sessions.py test-backend` checks it, and empty keeps the old OpenRouter-if-key behaviour.
- `SESSION_BACKFILL_DAYS` (default 7): on an installation with history, sessions that ended more than that many days ago get notes without an automatic AI summary, and a cycle that writes more than three session notes sends one notification instead of one per note. `sessions.py retry` summarizes older sessions on demand.
- Full-text search across all transcripts (`bin/search.py`): an FTS5 index in the state database, refreshed every cycle, with `--since`, `--speaker`, prefix, `--raw`, and `--json` options. (#11)
- `WHISPER_TASK="translate"` translates speech in other languages straight into English instead of transcribing it; the task is validated by the doctor and recorded in each note's front matter (#13, contributed by @anni-x1).

### Fixed

- The desktop window keeps one instance per session (a second launch raises the window), carries the app icon in the dock (the menu entry and icon are now named after the window's id, `io.github.aaacharlie.UsbAudioTranscriber`), and got a face: a status card on Home with the icon, the pipeline's state in one line, a progress bar while transcribing, and icons on every row; page titles use the desktop's accent colour.
- Clicking the app while its window is buried now raises the window. The menu entry asks the desktop for an activation token (`StartupNotify=true`), `panel.py open` becomes the window process instead of spawning it, and the window carries its id as its X11 class, so the desktop treats the click as permission to take focus rather than showing "USB Audio Transcriber is ready".
- The menu entry names the icon by its full path, the installer bumps the icon theme folder and refreshes a stale `icon-theme.cache`, so the microphone shows in the menu and the dock right after an update; a leftover cache had turned it into a gear.
- Updating restarts a running panel server (`systemctl --user try-restart`), so the new code is what the window talks to straight away.
- The panel's status no longer walks every mounted drive on every refresh: the "on the recorder" count is refreshed in the background at most every 30 seconds, `bin/ingest.py` skips hidden and system folders and looks at most four levels deep for the recorder's folder, and the window never stacks status requests, keeps the last good values, and reports an outage only after two failures in a row. Before, an external drive with many files made `/api/status` time out ("Panel unreachable") and kept the disk busy.

## [1.0.0] - 2026-09-05

First tagged release. Everything below is new relative to the initial public code.

### Added

- One-command installer (`bootstrap.sh`) that clones or updates the source and runs `install.sh`.
- First-run setup wizard (`bin/setup.py`) that finds Obsidian vaults (native, Flatpak, and Snap installs) and writes `VAULT_DIR`, the summary subject, and an optional OpenRouter key into `config.env` without touching anything else.
- Session notes (`bin/sessions.py`): recordings less than `SESSION_GAP_MIN` minutes apart become one note with `[[wikilinks]]` to every transcript and a combined transcript in order; with a key, an AI summary generated from `prompts/session-summary.md`. `list`, `retry`, and `rebuild --date` commands.
- Plug-in trigger: a systemd user path unit starts a cycle seconds after a drive mounts; `run-cycle.sh --wait` waits for a running cycle instead of skipping.
- Folder watching (`WATCH_DIRS`): recursive scanning of synced or shared folders; sources found there are never deleted.
- Desktop notifications with click-to-open (`NOTIFY`), including a failure notice.
- Headless mode (`HEADLESS`): the progress window is skipped without a display, `zenity` is optional, and the doctor warns when user lingering is off.
- Optional speaker labels with pyannote.audio (`DIARIZATION`, `./install.sh --with-diarization`).
- `FILE_SUMMARY` switch for per-recording summaries, and a shared OpenRouter client in `bin/llm.py`.
- Documentation: Obsidian guide, session notes, headless and Raspberry Pi setup, speaker labels, a README rewrite with the recorder test and the summary workflow, and hero and social preview images.
- Release workflow (`.github/workflows/release.yml`) and this changelog.

### Changed

- `zenity` is optional at install time; missing desktop tools are warnings in the doctor.
- The doctor reports the plug-in trigger and validates every new setting.

### Fixed

- Every successful run was recorded as "Transcription failed" in the progress state because the catch-all handler also caught `SystemExit`, so the desktop window could show the failure text at the end of a good run.
