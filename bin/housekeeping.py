#!/usr/bin/env python3
"""Keep the archive from filling the disk: compress old recordings.

With ARCHIVE_COMPRESS_DAYS set, an archived recording that has been transcribed
and is older than that many days is converted to Opus at speech quality (a WAV
shrinks to a few percent of its size) and the original is removed. Transcripts,
notes, search, and playback keep working: the sidecars follow the audio to its
new name and the state database is updated.

    housekeeping.py            the cycle's call: works at most once an hour
    housekeeping.py --now      compress what is due right away
    housekeeping.py --dry-run  list what would be compressed, change nothing

The original is deleted only after the compressed copy exists, has the same
length, and is flushed to disk. An interrupted run is finished by the next one.
"""
import argparse
import fcntl
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from model_profiles import ALL_PROFILES, artifact_path, completed_layout, failure_path, \
    profiles_for_config
from pipeline_config import ROOT, load, log, sync_directory

COMPRESSED_SUFFIX = ".opus"
# The half-made copy. Not ".partial": the cycle's import sweeps those as its own
# leftovers every minute, which took the file from under a running conversion.
PARTIAL_SUFFIX = ".compressing"
BITRATE = "32k"
# A file that does not shrink to at most this share of its size is left as it
# is (a low-bitrate MP3 gains nothing from another lossy pass).
WORTH_IT = 0.7
BUDGET_SECONDS = 5 * 60       # one cycle spends at most this long here
REST_SECONDS = 60 * 60        # between runs while work remains
IDLE_SECONDS = 24 * 60 * 60   # between runs when nothing was due
# A failure that may be the machine's (a full disk, a read-only archive, an
# ffmpeg without Opus) is tried again after this long; `--now` tries at once.
RETRY = "retry: "
RETRY_SECONDS = 24 * 60 * 60
STAMP = ROOT / "var" / "state" / "housekeeping.json"
LOCK_FILE = ROOT / "var" / "state" / "housekeeping.lock"


def human(size):
    """A byte count as people read it."""
    for unit, scale in (("GB", 1e9), ("MB", 1e6), ("kB", 1e3)):
        if size >= scale:
            return f"{size / scale:.1f} {unit}"
    return f"{int(size)} bytes"


def keep_days(config):
    """ARCHIVE_COMPRESS_DAYS as a number, or None when compression is off."""
    try:
        days = int(config.get("ARCHIVE_COMPRESS_DAYS", "").strip() or 0)
    except ValueError:
        return None
    return days if days > 0 else None


def init_db(con):
    con.execute(
        """CREATE TABLE IF NOT EXISTS housekeeping (
               sha256 TEXT PRIMARY KEY, original TEXT, compressed TEXT,
               outcome TEXT, bytes_before INTEGER, bytes_after INTEGER, at TEXT
           )"""
    )
    # Before 1.4 these two were final, although a full disk or a swept file
    # caused them as easily as the recording did. Neither is written any more.
    con.execute("UPDATE housekeeping SET outcome=? WHERE outcome IN "
                "('kept: conversion failed', 'kept: length differs')", (RETRY + "earlier failure",))
    con.commit()


def single_audio_track(path):
    """True when the file is one audio stream and nothing else worth keeping,
    False when compressing it would drop a picture or a second track, None
    when ffprobe cannot say. Cover art does not count as a picture."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries",
             "stream=codec_type:stream_disposition=attached_pic", "-of", "json", str(path)],
            capture_output=True, text=True, check=False, timeout=120)
        streams = json.loads(result.stdout)["streams"]
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        return None
    audio = sum(1 for stream in streams if stream.get("codec_type") == "audio")
    video = sum(1 for stream in streams if stream.get("codec_type") == "video"
                and not (stream.get("disposition") or {}).get("attached_pic"))
    return audio == 1 and video == 0


def duration(path):
    """Length of an audio file in seconds, by ffprobe; None when it cannot say."""
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, check=False, timeout=120)
        return float(result.stdout.strip())
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def convert(source, target):
    """Encode `source` as Opus into `target`; returns an error text or None."""
    try:
        result = subprocess.run(
            ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", str(source), "-vn",
             "-map_metadata", "0", "-c:a", "libopus", "-b:a", BITRATE, "-application", "voip",
             "-f", "opus", str(target)],
            capture_output=True, text=True, check=False, timeout=3600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"{type(exc).__name__}: {exc}"
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        return detail[-1] if detail else f"ffmpeg exited {result.returncode}"
    return None


def same_length(before, after):
    """Whether two durations agree: within a second, or one percent on long files."""
    if before is None or after is None or before <= 0:
        return False
    return abs(before - after) <= max(1.0, before * 0.01)


def sidecars(audio):
    """Every file that belongs to a recording: "<audio name>.<anything>"."""
    prefix = audio.name + "."
    try:
        return sorted(path for path in audio.parent.iterdir()
                      if path.name.startswith(prefix) and path.is_file()
                      and not path.name.endswith(PARTIAL_SUFFIX))
    except OSError:
        return []


def notes_of(audio, config):
    """The transcript notes a recording's completion markers name."""
    notes = []
    for profile in {*profiles_for_config(config), *ALL_PROFILES}:
        for layout in (False, True):
            marker = artifact_path(audio, profile, ".complete.json", layout)
            try:
                note = json.loads(marker.read_text(encoding="utf-8")).get("note")
            except (OSError, ValueError):
                continue
            if note and Path(note) not in notes:
                notes.append(Path(note))
    return notes


def repoint_note(note, old, new):
    """Change the note's "audio:" line to the new file, and nothing else. A note
    whose line was edited or removed is left exactly as it is."""
    try:
        lines = note.read_text(encoding="utf-8").split("\n")
    except (OSError, UnicodeDecodeError):
        return False
    # The transcriber writes the path with links followed; the state database
    # holds it as configured. With the archive behind a symlink the two differ.
    for before, after in ((old, new), (old.resolve(), new.resolve())):
        wanted = f"audio: {before}"
        if lines.count(wanted) == 1:
            lines[lines.index(wanted)] = f"audio: {after}"
            break
    else:
        return False
    temp = note.with_name(f".{note.name}.{os.getpid()}.tmp")
    try:
        temp.write_text("\n".join(lines), encoding="utf-8")
        shutil.copymode(note, temp)
        temp.replace(note)
    finally:
        temp.unlink(missing_ok=True)
    return True


def finish(con, config, digest, old, new):
    """Everything after the compressed file exists under its final name. Each
    step is safe to repeat, so a run that died halfway is completed by calling
    this again."""
    notes = notes_of(old, config) or notes_of(new, config)
    before = old.stat().st_size if old.exists() else None
    con.execute("UPDATE seen SET archived_to=?, bytes=? WHERE sha256=?",
                (str(new), new.stat().st_size, digest))
    con.commit()
    for path in sidecars(old):
        path.rename(new.with_name(new.name + path.name[len(old.name):]))
    for note in notes:
        repoint_note(note, old, new)
    old.unlink(missing_ok=True)
    sync_directory(new.parent)
    con.execute("UPDATE housekeeping SET outcome='compressed', bytes_after=?, at=?, "
                "bytes_before=COALESCE(?, bytes_before) WHERE sha256=?",
                (new.stat().st_size, datetime.now().isoformat(timespec="seconds"), before, digest))
    con.commit()


def resume(con, config):
    """Finish, or undo, whatever an interrupted run left behind."""
    rows = con.execute(
        "SELECT sha256, original, compressed FROM housekeeping WHERE outcome='converting'").fetchall()
    for digest, original, compressed in rows:
        old, new = Path(original), Path(compressed)
        if new.is_file():
            log(f"  finishing the interrupted compression of {old.name}")
            finish(con, config, digest, old, new)
        else:  # it died before the compressed file was in place: nothing changed
            con.execute("DELETE FROM housekeeping WHERE sha256=?", (digest,))
            con.commit()


def interrupted(config):
    """Whether a run died between putting the compressed file in place and
    finishing its paperwork. Checked on every cycle, so it only reads."""
    try:
        if not Path(config["STATE_DB"]).is_file():  # connect() would create it
            return False
        con = sqlite3.connect(config["STATE_DB"], timeout=30)
    except (sqlite3.Error, KeyError, OSError):
        return False
    try:
        return con.execute(
            "SELECT 1 FROM housekeeping WHERE outcome='converting' LIMIT 1").fetchone() is not None
    except sqlite3.Error:  # no table yet: nothing was ever started
        return False
    finally:
        con.close()


def sweep(config):
    """Remove half-made copies a killed run left in the archive."""
    try:
        for leftover in Path(config["ARCHIVE_DIR"]).rglob(f"*{COMPRESSED_SUFFIX}{PARTIAL_SUFFIX}"):
            if leftover.is_file():
                leftover.unlink(missing_ok=True)
    except OSError:
        pass


def candidates(con, config, days, now=None, retry_all=False):
    """(digest, audio) of recordings due for compression, oldest first. A
    recording whose last attempt failed for a reason that may have passed is
    due again a day later, or at once when the run was asked for by hand."""
    now = now or datetime.now()
    try:
        limit = (now - timedelta(days=days)).timestamp()
    except OverflowError:  # a number of days longer than the calendar: nothing is that old
        return []
    again = "9999" if retry_all else (
        now - timedelta(seconds=RETRY_SECONDS)).isoformat(timespec="seconds")
    queue = Path(config["QUEUE_DIR"])
    profiles = profiles_for_config(config)
    profile, comparison = profiles[-1], len(profiles) > 1
    try:
        rows = con.execute(
            "SELECT seen.sha256, seen.archived_to FROM seen "
            "LEFT JOIN housekeeping ON housekeeping.sha256 = seen.sha256 "
            "WHERE seen.transcribed=1 AND seen.archived_to IS NOT NULL "
            "AND (housekeeping.sha256 IS NULL OR "
            "(housekeeping.outcome LIKE ? AND housekeeping.at <= ?))",
            (RETRY + "%", again)).fetchall()
    except sqlite3.OperationalError:
        return []
    due = []
    for digest, archived in rows:
        audio = Path(archived)
        if audio.suffix.lower() == COMPRESSED_SUFFIX:
            continue
        try:
            recorded = audio.stat().st_mtime
        except OSError:
            continue
        if recorded > limit:
            continue
        if completed_layout(audio, profile, comparison) is None:
            continue  # not transcribed under the current settings: keep the original
        if (queue / audio.name).is_symlink() or failure_path(audio).exists():
            continue
        due.append((recorded, digest, audio))
    return [(digest, audio) for _recorded, digest, audio in sorted(due)]


def compress(con, config, digest, audio):
    """Compress one recording. Returns bytes saved (0 when it was left alone)."""
    new = audio.with_suffix(COMPRESSED_SUFFIX)
    stamp = datetime.now().isoformat(timespec="seconds")
    size = audio.stat().st_size

    def leave(outcome):
        con.execute("INSERT OR REPLACE INTO housekeeping VALUES (?,?,?,?,?,?,?)",
                    (digest, str(audio), None, outcome, size, size, stamp))
        con.commit()
        return 0

    if new.exists():
        log(f"  {audio.name}: {new.name} already exists, left as it is")
        return leave("kept: name taken")
    single = single_audio_track(audio)
    if single is False:
        log(f"  {audio.name}: has a picture or a second sound track, which a compressed "
            "copy would lose; left as it is")
        return leave("kept: not a single audio track")
    if single is None:
        log(f"  {audio.name}: could not be examined, left as it is for now")
        return leave(RETRY + "could not be examined")
    partial = new.with_name(new.name + PARTIAL_SUFFIX)
    verdict = None
    try:
        error = convert(audio, partial)
        if error:
            log(f"  {audio.name}: could not be compressed ({error}), left as it is for now")
            verdict = RETRY + "conversion failed"
        elif not partial.is_file():
            log(f"  {audio.name}: the compressed copy disappeared, left as it is for now")
            verdict = RETRY + "copy disappeared"
        elif not same_length(duration(audio), duration(partial)):
            log(f"  {audio.name}: the compressed copy has a different length, original kept")
            verdict = "kept: copy has a different length"
        elif partial.stat().st_size > size * WORTH_IT:
            verdict = "kept: already small"
        else:
            status = audio.stat()
            # The recording's time lives in the mtime, to the nanosecond.
            os.utime(partial, ns=(status.st_atime_ns, status.st_mtime_ns))
            partial.chmod(0o600)
            with partial.open("rb") as handle:
                os.fsync(handle.fileno())
            con.execute("INSERT OR REPLACE INTO housekeeping VALUES (?,?,?,?,?,?,?)",
                        (digest, str(audio), str(new), "converting", size, None, stamp))
            con.commit()
            os.replace(partial, new)
    finally:
        # Before any row is written: on a full disk the half-made copy is what
        # fills it. And a read-only archive must not turn this into a crash.
        try:
            partial.unlink(missing_ok=True)
        except OSError:
            pass
    if verdict:
        return leave(verdict)
    finish(con, config, digest, audio, new)
    saved = size - new.stat().st_size
    log(f"  compressed {audio.name} -> {new.name} ({human(size)} to {human(new.stat().st_size)})")
    return saved


def due_now(now=None):
    """Whether the cycle's call should do anything yet."""
    try:
        state = json.loads(STAMP.read_text(encoding="utf-8"))
        return (now or time.time()) >= float(state.get("next_run", 0))
    except (OSError, ValueError, TypeError):
        return True


def schedule(seconds):
    temp = STAMP.with_name(f".{STAMP.name}.{os.getpid()}.tmp")
    try:
        STAMP.parent.mkdir(parents=True, exist_ok=True)
        temp.write_text(json.dumps({"next_run": time.time() + seconds}), encoding="utf-8")
        temp.replace(STAMP)
    except OSError as exc:  # a full disk: say so, and let the cycle carry on
        log(f"  could not note when to compress next ({exc})")
        temp.unlink(missing_ok=True)


def run(config, now_flag=False, dry_run=False, budget=BUDGET_SECONDS):
    days = keep_days(config)
    if days is None:
        if now_flag or dry_run:
            log("Compression is off: set ARCHIVE_COMPRESS_DAYS (Settings, Archive) to turn it on.")
        return 0
    if shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None:
        log("Compression needs ffmpeg and ffprobe; skipped.")
        return 0 if not now_flag else 1
    con = sqlite3.connect(config["STATE_DB"], timeout=30)
    try:
        init_db(con)
        if not dry_run:
            resume(con, config)
            sweep(config)
        due = candidates(con, config, days, retry_all=now_flag)
        if dry_run:
            for _digest, audio in due:
                log(f"  would compress {audio.name} ({human(audio.stat().st_size)})")
            log(f"{len(due)} recording(s) older than {days} days would be compressed.")
            return 0
        deadline = time.monotonic() + budget
        saved = done = handled = 0
        stopped = False
        for digest, audio in due:
            if time.monotonic() >= deadline:
                break
            try:
                freed = compress(con, config, digest, audio)
            except (OSError, sqlite3.Error) as exc:
                # The disk or the database, not this recording: stop here and
                # come back in an hour, not on every one-minute cycle.
                log(f"  {audio.name}: {type(exc).__name__}: {exc}; compression stops for now")
                stopped = True
                break
            handled += 1
            saved += freed
            done += 1 if freed else 0
        remaining = len(due) - handled
        if done:
            log(f"Compressed {done} old recording(s), freeing {human(saved)}.")
        elif now_flag and not stopped:
            log("No recordings are due for compression.")
        if now_flag and remaining and not stopped:
            log(f"{remaining} more recording(s) are due; run it again to continue.")
        if not now_flag:
            schedule(REST_SECONDS if remaining else IDLE_SECONDS)
        return 0
    finally:
        con.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--now", action="store_true", help="compress what is due right away")
    parser.add_argument("--dry-run", action="store_true", help="list what would be compressed")
    args = parser.parse_args(argv)
    config = load()
    idle = not (args.now or args.dry_run) and (keep_days(config) is None or not due_now())
    if idle and not interrupted(config):
        return 0
    LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(LOCK_FILE, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Another housekeeping run is working; nothing to do.")
            return 0
        if idle:  # nothing is due, but a run that died halfway is finished whatever the schedule
            con = sqlite3.connect(config["STATE_DB"], timeout=30)
            try:
                init_db(con)
                resume(con, config)
            finally:
                con.close()
            return 0
        return run(config, now_flag=args.now, dry_run=args.dry_run,
                   budget=BUDGET_SECONDS if not args.now else 3600)


if __name__ == "__main__":
    sys.exit(main())
