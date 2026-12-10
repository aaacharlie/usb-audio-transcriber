#!/usr/bin/env python3
"""Transcribe queued audio with faster-whisper and write Markdown notes."""
import argparse
import fnmatch
import gc
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import diarize
import notify
from llm import backend_from_config, split_windows
from model_profiles import (ALL_PROFILES, MAX_ATTEMPTS, artifact_path, artifacts_complete,
                            decoding_options, failure_path, language_problem, profiles_for_config, read_failure,
                            set_aside)
from pipeline_config import load, log, read_progress, sync_directory, write_progress

def thread_count(setting, available=None):
    """Processor threads for transcription: the setting, or every thread when it
    is empty or not a number. Fewer threads leave the machine responsive."""
    available = available or os.cpu_count() or 8
    try:
        wanted = int(str(setting).strip() or 0)
    except ValueError:
        wanted = 0
    return min(wanted, available) if wanted > 0 else available


CFG = {}
CONFIG_ERROR = None


def configure(config=None):
    """Read the settings into this module's globals; raises on a config that
    cannot be read or holds a value that cannot be understood, leaving the
    previous settings in place."""
    global CFG, QUEUE, VAULT, STATE_DB, MODEL_PROFILES, DEVICE, COMPUTE, LANG, TASK, VOCABULARY
    global THREADS, VAD, VAD_MS, BACKEND, FILE_SUMMARY, WINDOW, DIARIZE, HF_TOKEN
    global DIARIZATION_MODEL, DIARIZATION_MIN, DIARIZATION_MAX, CONFIG_ERROR
    config = load() if config is None else config
    settings = {
        "QUEUE": Path(config["QUEUE_DIR"]),
        "VAULT": Path(config["VAULT_DIR"]),
        "STATE_DB": Path(config["STATE_DB"]),
        "MODEL_PROFILES": profiles_for_config(config),
        "DEVICE": config.get("WHISPER_DEVICE", "cpu"),
        "COMPUTE": config.get("WHISPER_COMPUTE", "int8"),
        # "EN" is en. An empty value lets the model detect the language.
        "LANG": config.get("WHISPER_LANG", "en").strip().lower() or None,
        "TASK": config.get("WHISPER_TASK", "transcribe") or "transcribe",
        # Names and terms you say often, given to the model as a hint for every
        # part of a recording so it spells them the way you do.
        "VOCABULARY": " ".join(config.get("WHISPER_VOCABULARY", "").split()),
        "THREADS": thread_count(config.get("WHISPER_THREADS", "")),
        "VAD": config.get("VAD_ENABLED", "1") == "1",
        "VAD_MS": int(config.get("VAD_MIN_SILENCE_MS", "1200")),
        "BACKEND": backend_from_config(config),
        "FILE_SUMMARY": config.get("FILE_SUMMARY", "1").strip() == "1",
        "WINDOW": int(config.get("MAP_WINDOW_CHARS", "80000")),
        "DIARIZE": config.get("DIARIZATION", "0").strip() == "1",
        "HF_TOKEN": config.get("HF_TOKEN", "").strip(),
        "DIARIZATION_MODEL": config.get("DIARIZATION_MODEL", "").strip() or diarize.DEFAULT_MODEL,
        "DIARIZATION_MIN": config.get("DIARIZATION_MIN_SPEAKERS", "").strip(),
        "DIARIZATION_MAX": config.get("DIARIZATION_MAX_SPEAKERS", "").strip(),
    }
    # A language the model does not know would fail every recording in turn,
    # and set each aside for a day: it is the setting that is wrong, not them.
    problem = language_problem(config.get("WHISPER_LANG", "en"))
    if problem:
        raise ValueError(problem)
    globals().update(settings)  # only once every value was worked out
    CFG, CONFIG_ERROR = config, None


# A config that cannot be read must not kill the script while it is being
# loaded: nothing could then tell the desktop. The error is kept, and raised
# again inside main(), where run() records it and sends the notification.
try:
    configure()
except Exception as exc:
    CONFIG_ERROR = exc


def require_config():
    """Read the settings again if the first attempt failed, raising what is wrong
    with them. A config.env repaired since then is picked up here."""
    if CONFIG_ERROR is not None:
        configure()


DIARIZER = None
SECTIONS = (
    "## Summary\nA short paragraph.\n\n"
    "## Topics\nBullet list of distinct topics or conversations.\n\n"
    "## Action Items\nBullet list, or 'None identified'. Do not invent commitments.\n\n"
    "## People & Entities\nNames, companies, addresses and dollar figures mentioned."
)


def hhmmss(seconds):
    return str(timedelta(seconds=int(seconds or 0)))


def write_private_text(path, text):
    """Atomically and durably write sensitive text with user-only permissions."""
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


def summarize(transcript):
    """Optionally summarize one recording; no configured backend keeps it local."""
    if BACKEND is None or not FILE_SUMMARY:
        return None
    try:
        if len(transcript) <= WINDOW:
            return BACKEND.complete(
                "You are summarizing a raw audio transcript. It may contain multiple "
                f"conversations. Produce markdown with exactly these sections:\n\n{SECTIONS}"
                f"\n\nTRANSCRIPT:\n{transcript}", max_tokens=2000,
            )
        partials = []
        windows = split_windows(transcript, WINDOW)
        log(f"  long transcript: map-reduce over {len(windows)} windows")
        for number, chunk in enumerate(windows, 1):
            partials.append(BACKEND.complete(
                f"Summarize part {number} of {len(windows)} of an audio transcript. "
                "State only topics, commitments, and entities actually mentioned.\n\n"
                f"PART {number}:\n{chunk}", max_tokens=1200))
        joined = "\n\n---\n\n".join(
            f"PART {number} SUMMARY:\n{partial}"
            for number, partial in enumerate(partials, 1))
        return BACKEND.complete(
            f"Merge these sequential transcript summaries. Produce markdown with exactly "
            f"these sections:\n\n{SECTIONS}\n\n{joined}", max_tokens=2500)
    except Exception as exc:
        log(f"  summarization failed ({exc}) - writing transcript only")
        return None


def label_speakers(audio, segments):
    """Attach speaker labels when enabled; a failure never blocks transcription."""
    global DIARIZER
    if not DIARIZE or not segments:
        return segments
    try:
        if DIARIZER is None:
            log(f"Loading diarization pipeline '{DIARIZATION_MODEL}' ...")
            DIARIZER = diarize.load_pipeline(DIARIZATION_MODEL, HF_TOKEN)
        turns = diarize.diarize(DIARIZER, audio, DIARIZATION_MIN, DIARIZATION_MAX)
        labelled = diarize.assign_speakers(segments, turns)
        log(f"  speakers found: {len(diarize.speaker_names(labelled))}")
        return labelled
    except Exception as exc:
        log(f"  speaker labelling failed ({exc}) - continuing without speakers")
        return segments


def write_note(audio, segments, duration, summary_md, profile, comparison=False,
               status="complete", task=None):
    timestamp = datetime.fromtimestamp(audio.stat().st_mtime)
    VAULT.mkdir(parents=True, exist_ok=True)
    profile_suffix = f" {profile.key}" if comparison else ""
    note = VAULT / f"{timestamp:%Y-%m-%d} {timestamp:%H%M} transcript{profile_suffix}.md"
    number = 1
    while note.exists():
        note = VAULT / (
            f"{timestamp:%Y-%m-%d} {timestamp:%H%M} "
            f"transcript{profile_suffix} {number}.md"
        )
        number += 1
    speech = sum(segment["end"] - segment["start"] for segment in segments)
    speakers = diarize.speaker_names(segments)
    effective_task = TASK if task is None else task
    lines = ["---", f"date: {timestamp:%Y-%m-%d}", f"time: {timestamp:%H:%M}",
             "type: transcript", "source: recorder", f"audio: {audio}",
             f"duration_min: {round(duration / 60, 1)}",
             f"speech_min: {round(speech / 60, 1)}", f"model: {profile.model_id}",
             f"model_profile: {profile.key}",
             f"task: {effective_task}",
             f"transcription_status: {status}"]
    if speakers:
        lines.append(f"speakers: {len(speakers)}")
    lines += ["tags: [transcript, inbox]", "---", "",
              f"# {timestamp:%A, %B %d %Y} - {timestamp:%H:%M}", ""]
    if summary_md:
        lines += [summary_md, "", "---", ""]
    if status == "no_speech":
        lines += ["> No speech was detected in this recording.", ""]
    lines += ["## Transcript", ""]
    for segment in segments:
        speaker = segment.get("speaker")
        label = f" {speaker}:" if speaker else ""
        lines.extend([f"**[{hhmmss(segment['start'])}]{label}** {segment['text'].strip()}",
                      ""])
    write_private_text(note, "\n".join(lines))
    return note


class RecordingFailed(Exception):
    """This recording could not be decoded or transcribed. Only that counts
    against a recording: a notes folder that is unreachable or a full disk is
    the machine's problem, fails the cycle as before, and is tried again a
    minute later without setting any recording aside."""


def record_failure(audio, exc):
    """Count a failed attempt at one recording next to its audio; returns the count."""
    attempts = (read_failure(audio) or {}).get("attempts", 0) + 1
    # The decoder quotes the full archive path; the file name says as much.
    reason = str(exc).replace(str(audio), audio.name)
    write_private_text(failure_path(audio), json.dumps({
        "attempts": attempts,
        "error": f"{type(exc).__name__}: {reason}"[:300],
        "at": datetime.now().isoformat(timespec="seconds"),
    }, indent=2))
    return attempts


def queue_mtime(item):
    """Sort queued recordings newest-first without failing on dangling symlinks."""
    try:
        return item.resolve().stat().st_mtime
    except OSError:
        return 0.0


def main():
    require_config()
    QUEUE.mkdir(parents=True, exist_ok=True)
    audio_exts = {"." + entry.strip().lstrip(".").lower()
                  for entry in CFG["AUDIO_EXTS"].split(",") if entry.strip()}
    audio_exts.add(".opus")  # what housekeeping compresses old recordings to (--redo)
    queued = sorted(
        (path for path in QUEUE.iterdir()
         if (path.is_file() or path.is_symlink()) and path.suffix.lower() in audio_exts),
        key=queue_mtime, reverse=True)
    # A recording that failed MAX_ATTEMPTS times waits a day before its next try,
    # so it neither blocks the others nor burns the processor every minute.
    pending = [item for item in queued if not set_aside(item.resolve())]
    if not pending:
        if queued:
            log(f"Queue empty ({len(queued)} recording(s) set aside after repeated failures).")
        else:
            log("Queue empty.")
        write_progress(active=False, phase="Queue empty", total_files=0, files_completed=0)
        return 0

    # Imported only when there is work: loading the libraries takes a second or
    # two of processor time, and the timer runs this script every minute.
    from faster_whisper import WhisperModel
    comparison = len(MODEL_PROFILES) > 1
    total_work = len(pending) * len(MODEL_PROFILES)
    completed = 0
    notes_written = []
    failed = {}
    con = sqlite3.connect(STATE_DB)
    try:
        for profile in MODEL_PROFILES:
            phase = f"Loading {profile.label}"
            write_progress(active=True, phase=phase, total_files=total_work,
                           files_completed=completed, current_file=pending[0].name,
                           current_percent=0)
            log(f"Loading '{profile.model_id}' on {DEVICE}/{COMPUTE} ...")
            model = WhisperModel(profile.model_id, device=DEVICE, compute_type=COMPUTE,
                                 cpu_threads=THREADS)
            for item in pending:
                audio = item.resolve()
                if not audio.exists() or item in failed:
                    completed += 1
                    continue
                if artifacts_complete(audio, profile, comparison):
                    log(f"Skipping completed {profile.key} pass for {audio.name}")
                    completed += 1
                    continue
                try:
                    note = transcribe_one(model, audio, profile, comparison,
                                          total_work, completed)
                except RecordingFailed as wrapped:  # one unreadable recording must not stop the rest
                    exc = wrapped.__cause__ or wrapped
                    failed[item] = attempts = record_failure(audio, exc)
                    log(f"  !! {audio.name} failed ({type(exc).__name__}: {exc}); "
                        f"attempt {attempts}")
                else:
                    earlier = read_failure(audio) or {}
                    failure_path(audio).unlink(missing_ok=True)
                    if earlier.get("attempts", 0) >= MAX_ATTEMPTS:
                        day = datetime.fromtimestamp(audio.stat().st_mtime)
                        log(f"  {audio.name} had been set aside and is transcribed now. If its "
                            "session note still says it could not be transcribed, press Summarize "
                            f"on that session or run sessions.py rebuild --date {day:%Y-%m-%d}.")
                    notes_written.append(note)
                completed += 1
            del model
            gc.collect()

        for item in pending:
            audio = item.resolve()
            if item in failed:
                continue  # stays queued for its next attempt
            if audio.exists():
                # The stored path is the one the queue link was made from; with a
                # symlink inside ARCHIVE_DIR it differs from the resolved path.
                stored = {str(audio)}
                if item.is_symlink():
                    stored.add(os.readlink(item))
                for path in stored:
                    con.execute("UPDATE seen SET transcribed=1 WHERE archived_to=?", (path,))
                con.commit()
            item.unlink(missing_ok=True)
    finally:
        con.close()
    write_progress(active=False, phase="Transcription complete", total_files=total_work,
                   files_completed=completed, current_percent=100, eta_seconds=0)
    announce(notes_written)
    announce_failures(failed)
    return 0


def transcribe_one(model, audio, profile, comparison, total_work, completed):
    """One pass over one recording: sidecars, note, completion marker. Returns the note."""
    log(f"Transcribing {audio.name} with {profile.model_id} ...")
    started = time.time()
    write_progress(active=True, phase=f"Transcribing ({profile.label})",
                   total_files=total_work, files_completed=completed,
                   current_file=audio.name,
                   current_percent=0,
                   eta_seconds=None)
    kwargs = {"language": LANG, "task": TASK, "beam_size": 5, **decoding_options(profile)}
    if VOCABULARY:
        kwargs["hotwords"] = VOCABULARY
    if VAD:
        kwargs.update(vad_filter=True,
                      vad_parameters={"min_silence_duration_ms": VAD_MS})
    segments, last_update = [], 0.0
    try:
        # Decoding is lazy: a damaged file can fail here or at any segment.
        segment_iter, info = model.transcribe(str(audio), **kwargs)
        iterator = iter(segment_iter)
    except Exception as exc:
        raise RecordingFailed(str(exc)) from exc
    while True:
        try:
            segment = next(iterator)
        except StopIteration:
            break
        except Exception as exc:
            raise RecordingFailed(str(exc)) from exc
        segments.append({"start": segment.start, "end": segment.end,
                         "text": segment.text})
        now = time.time()
        if now - last_update >= 1:
            file_percent = min(99, int((segment.end / info.duration) * 100)) \
                if info.duration else 0
            elapsed = now - started
            eta = int(elapsed * (100 - file_percent) / file_percent) \
                if file_percent else None
            write_progress(active=True,
                           phase=f"Transcribing ({profile.label})",
                           total_files=total_work, files_completed=completed,
                           current_file=audio.name, current_percent=file_percent,
                           eta_seconds=eta)
            last_update = now
    if segments and DIARIZE:
        write_progress(active=True, phase="Labelling speakers",
                       total_files=total_work, files_completed=completed,
                       current_file=audio.name, current_percent=99,
                       eta_seconds=None)
        segments = label_speakers(audio, segments)
    if not segments:
        write_private_text(
            artifact_path(audio, profile, ".json", comparison),
            json.dumps({"duration": info.duration,
                        "model": profile.model_id,
                        "profile": profile.key,
                        "status": "no_speech", "segments": []}, indent=2),
        )
        write_private_text(
            artifact_path(audio, profile, ".txt", comparison), ""
        )
        note = write_note(audio, [], info.duration, None, profile,
                          comparison, status="no_speech", task=TASK)
        write_marker(audio, profile, comparison, "no_speech", note)
        log(f"  no speech detected -> {note.name}")
        return note
    write_private_text(
        artifact_path(audio, profile, ".json", comparison),
        json.dumps({"duration": info.duration, "model": profile.model_id,
                    "profile": profile.key, "segments": segments}, indent=2),
    )
    full_text = diarize.plain_text(segments)
    write_private_text(
        artifact_path(audio, profile, ".txt", comparison), full_text
    )
    note = write_note(audio, segments, info.duration, summarize(full_text),
                      profile, comparison, task=TASK)
    write_marker(audio, profile, comparison, "complete", note)
    elapsed = time.time() - started
    log(f"  {profile.key} done in {hhmmss(elapsed)} "
        f"({info.duration / elapsed:.1f}x realtime) -> {note.name}")
    return note


def write_marker(audio, profile, comparison, status, note):
    """The completion marker, written last. If it cannot be written the note goes
    too, so the next attempt does not leave a second copy of it in the vault."""
    try:
        write_private_text(
            artifact_path(audio, profile, ".complete.json", comparison),
            json.dumps({"status": status, "note": str(note)}, indent=2),
        )
    except BaseException:
        note.unlink(missing_ok=True)
        raise


def announce_failures(failed):
    """One notification when a recording is set aside, none for earlier attempts."""
    given_up = [item for item, attempts in failed.items() if attempts == MAX_ATTEMPTS]
    for item in given_up:
        log(f"  {item.name} is set aside after {MAX_ATTEMPTS} failed attempts. It is tried "
            f"again once a day, or on the next cycle after deleting "
            f"{failure_path(item.resolve())}")
    if len(given_up) == 1:
        notify.send("A recording could not be transcribed",
                    f"{given_up[0].name}: see var/logs/pipeline.log", config=CFG)
    elif given_up:
        notify.send("Recordings could not be transcribed",
                    f"{len(given_up)} recordings: see var/logs/pipeline.log", config=CFG)


def announce(notes):
    """Tell the desktop that notes are ready; clicking opens the note or folder."""
    if not notes:
        return
    if len(notes) == 1:
        notify.send("Transcript ready", notes[0].stem, open_path=notes[0], config=CFG)
    else:
        notify.send("Transcripts ready", f"{len(notes)} new notes in {VAULT.name}",
                    open_path=VAULT, config=CFG)


def forget_failures():
    """Give every recording that was set aside a fresh start on the next cycle."""
    require_config()
    forgotten = 0
    if QUEUE.is_dir():
        for item in QUEUE.iterdir():
            record = failure_path(item.resolve())
            if record.is_file():
                record.unlink()
                forgotten += 1
    if forgotten:
        log(f"{forgotten} failed recording(s) will be tried again on the next cycle.")
    else:
        log("No failed recordings are waiting.")
    return 0


def redo(patterns):
    """Queue archived recordings for a fresh transcription on the next cycle.

    A pattern is the archived file's name, with * and ? as wildcards
    ("20261206-*" is a whole day). The completion markers go, so every configured
    pass runs again; the earlier note stays in the vault beside the new one.
    """
    require_config()
    con = sqlite3.connect(STATE_DB)
    queued = 0
    try:
        rows = con.execute(
            "SELECT archived_to FROM seen WHERE archived_to IS NOT NULL").fetchall()
        for (archived,) in rows:
            audio = Path(archived)
            if not any(fnmatch.fnmatch(audio.name, pattern) or archived == pattern
                       for pattern in patterns):
                continue
            if not audio.is_file():
                log(f"  {audio.name}: the archived audio is gone, cannot transcribe it again")
                continue
            link = QUEUE / audio.name
            if link.exists() and not link.is_symlink():
                log(f"  {audio.name}: a different file of that name is in the queue, skipped")
                continue
            for profile in {*MODEL_PROFILES, *ALL_PROFILES}:
                for layout in (False, True):
                    artifact_path(audio, profile, ".complete.json", layout).unlink(missing_ok=True)
            failure_path(audio).unlink(missing_ok=True)
            con.execute("UPDATE seen SET transcribed=0 WHERE archived_to=?", (archived,))
            con.commit()
            QUEUE.mkdir(parents=True, exist_ok=True)
            if link.is_symlink() and not link.exists():
                link.unlink()  # a dangling entry left by a moved archive
            if not link.is_symlink():
                os.symlink(audio, link)
            queued += 1
            log(f"  {audio.name}: queued for a fresh transcription")
    finally:
        con.close()
    if queued:
        log(f"{queued} recording(s) will be transcribed again on the next cycle. Earlier notes "
            "are kept; after that cycle, run sessions.py rebuild --date for the day to refresh "
            "its session note.")
    else:
        log("No archived recording matches.")
    return 0 if queued else 1


FAILURE_REMINDER_SECONDS = 6 * 60 * 60


def failure_signature(exc):
    """The failure as one line that is the same from one cycle to the next. A
    file that could not be written is named by its temporary name, which holds
    the process number: left in, every minute's failure would look like news."""
    text = re.sub(r"\.\d+\.tmp\b", ".tmp", f"{type(exc).__name__}: {exc}")
    return text[:300]


def failure_is_news(signature, previous, now=None):
    """Whether a failed cycle deserves a notification: the timer retries every
    minute, so the same failure is announced once and then every six hours."""
    if previous.get("failure") != signature:
        return True
    try:
        told = datetime.fromisoformat(previous.get("failure_notified_at", ""))
    except (TypeError, ValueError):
        return True
    return ((now or datetime.now()) - told).total_seconds() >= FAILURE_REMINDER_SECONDS


def run():
    """Run main() and record a failure for the desktop before propagating it."""
    try:
        code = main()
    except BaseException as exc:
        signature = failure_signature(exc)
        previous = read_progress()
        update = {"active": False, "phase": "Transcription failed",
                  "error": type(exc).__name__, "failure": signature}
        if failure_is_news(signature, previous):
            update["failure_notified_at"] = datetime.now().isoformat(timespec="seconds")
            notify.send("Transcription failed",
                        f"{type(exc).__name__}: see var/logs/pipeline.log", config=CFG)
        write_progress(**update)
        raise
    if read_progress().get("failure"):
        write_progress(failure=None, failure_notified_at=None, error=None)
    return code


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forget-failures", action="store_true",
                        help="try recordings that failed three times again on the next "
                             "cycle instead of waiting a day")
    parser.add_argument("--redo", action="append", metavar="NAME", default=[],
                        help="transcribe an archived recording again on the next cycle; NAME "
                             "is its file name in the archive, * and ? allowed (repeatable)")
    arguments = parser.parse_args()
    if arguments.redo:
        sys.exit(redo(arguments.redo))
    sys.exit(forget_failures() if arguments.forget_failures else run())
