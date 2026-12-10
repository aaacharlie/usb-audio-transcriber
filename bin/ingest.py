#!/usr/bin/env python3
"""Import audio from removable media and watched folders, then enqueue it."""
import hashlib
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from model_profiles import set_aside
from pipeline_config import load, log, sync_directory, write_progress

def configure(config=None):
    """Read the settings into this module's globals.

    The functions below look the globals up each time they are called, so
    calling this again makes a long-running process (the control panel's
    recorder count) follow a change to config.env without a restart. Everything
    is worked out before anything is assigned: a config that cannot be read
    leaves the previous settings in place and raises.
    """
    global CFG, ARCHIVE, QUEUE, STATE_DB, EXTS, RECORDER_DIR, PURGE, WATCH_DIRS
    config = load() if config is None else config
    archive = Path(config["ARCHIVE_DIR"])
    queue = Path(config["QUEUE_DIR"])
    state_db = Path(config["STATE_DB"])
    # "mp3, .wav" and "mp3,wav" mean the same thing here and in transcribe.py.
    exts = {entry.strip().lstrip(".").lower()
            for entry in config["AUDIO_EXTS"].split(",") if entry.strip()}
    # Extra folders to scan recursively (sync folders, phone exports, network
    # shares). Sources found here are never purged: deleting a synced file would
    # propagate the deletion to every other device.
    watch_dirs = [
        Path(os.path.expandvars(os.path.expanduser(entry.strip())))
        for entry in config.get("WATCH_DIRS", "").split(":")
        if entry.strip()
    ]
    CFG, ARCHIVE, QUEUE, STATE_DB, EXTS = config, archive, queue, state_db, exts
    RECORDER_DIR = config.get("RECORDER_DIR", "RECORD")
    PURGE = config.get("PURGE_DEVICE", "0") == "1"
    WATCH_DIRS = watch_dirs


configure()
MOUNT_ROOTS = [
    Path("/media") / os.environ.get("USER", "root"),
    Path("/run/media") / os.environ.get("USER", "root"),
    Path("/mnt"),
]


def init_db():
    STATE_DB.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(STATE_DB)
    try:
        STATE_DB.chmod(0o600)
        con.execute(
            """CREATE TABLE IF NOT EXISTS seen (
                   sha256 TEXT PRIMARY KEY, orig_name TEXT, archived_to TEXT,
                   bytes INTEGER, imported_at TEXT, transcribed INTEGER DEFAULT 0
               )"""
        )
        con.commit()
    except BaseException:
        con.close()
        raise
    return con


def sha256(path, chunk=1 << 20):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(chunk):
            digest.update(block)
    return digest.hexdigest()


SETTLE_SECONDS = 3.0


def fingerprint(path):
    """(size, mtime in ns) of a source file, or None when it cannot be read."""
    try:
        status = path.stat()
    except OSError:
        return None
    return status.st_size, status.st_mtime_ns


def settled(paths, settle=None):
    """The paths whose size did not change over one shared wait: a recorder file
    still being written is left for a later cycle. One wait for all of them, not
    one per file."""
    before = {path: fingerprint(path) for path in paths}
    if before:
        time.sleep(SETTLE_SECONDS if settle is None else settle)
    steady = set()
    for path, first in before.items():
        if first is not None and first[0] > 4096:
            again = fingerprint(path)
            if again is not None and again[0] == first[0]:
                steady.add(path)
    return steady


def init_source_cache(con):
    """What each source file looked like when it was last hashed. A file left on
    the recorder or in a watched folder is recognised by path, size and
    modification time, so it is not read in full again on every cycle."""
    con.execute(
        """CREATE TABLE IF NOT EXISTS source_cache (
               path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER,
               sha256 TEXT, checked_at TEXT
           )"""
    )
    # Entries for files that have not been seen for half a year are dropped.
    con.execute("DELETE FROM source_cache WHERE checked_at < ?",
                ((datetime.now() - timedelta(days=180)).isoformat(timespec="seconds"),))
    con.commit()


def already_done(con, src, purging):
    """Whether this exact file was imported and dealt with before, judged without
    reading it. Never used for a file that would be purged: deleting from the
    recorder always follows a fresh checksum of both copies."""
    if purging:
        return False
    mark = fingerprint(src)
    if mark is None:
        return False
    row = con.execute(
        "SELECT seen.transcribed, seen.archived_to FROM source_cache "
        "JOIN seen ON seen.sha256 = source_cache.sha256 "
        "WHERE source_cache.path=? AND source_cache.size=? AND source_cache.mtime_ns=?",
        (str(src), mark[0], mark[1])).fetchone()
    if not row:
        return False
    # Transcribed, or set aside after repeated failures (still queued for its
    # daily retry): either way there is nothing for this cycle to do with it.
    return bool(row[0]) or bool(row[1] and set_aside(Path(row[1])))


def compressed_copy(con, digest, archived):
    """Whether the archived file is the compressed copy housekeeping made of
    this recording. Its checksum differs from the source's by design; it was
    checked against the original when it was made."""
    try:
        row = con.execute("SELECT compressed FROM housekeeping WHERE sha256=? AND "
                          "outcome='compressed'", (digest,)).fetchone()
    except sqlite3.OperationalError:  # no housekeeping has ever run
        return False
    return bool(row and row[0] == str(archived))


def remember_source(con, src, mark, digest):
    """Record a hashed source file, if it did not change while it was read."""
    if mark is None or fingerprint(src) != mark:
        return
    con.execute("INSERT OR REPLACE INTO source_cache VALUES (?,?,?,?,?)",
                (str(src), mark[0], mark[1], digest,
                 datetime.now().isoformat(timespec="seconds")))
    con.commit()


def sync_file_and_parent(path):
    """Flush copied file data and its directory entry to stable storage."""
    with path.open("rb") as handle:
        os.fsync(handle.fileno())
    sync_directory(path.parent)


# Folders never worth descending into on a mounted drive.
SKIP_DIRS = {"lost+found", "System Volume Information", "$RECYCLE.BIN", "node_modules", ".git"}
# A recorder keeps its folder at the top of the drive; the cap keeps a large
# external disk from being walked whole on every cycle and status refresh.
MAX_DEPTH = 4


def usable_name(name):
    """Linux allows file names that are not valid UTF-8; Python carries them as
    surrogate escapes that SQLite refuses. Such a file is skipped, not imported."""
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        log(f"  SKIP {name!r}: file name is not valid UTF-8, rename it to import it")
        return False
    return True


def find_candidates():
    found = []
    for root in MOUNT_ROOTS:
        if not root.exists():
            continue
        try:
            # A symlink under /mnt that points into a home folder is not a drive.
            mounts = sorted(mount for mount in root.iterdir()
                            if mount.is_dir() and not mount.is_symlink())
        except OSError:
            continue
        for mount in mounts:
            found.extend(scan_mount(mount))
    return found


def drive_of(src):
    """The mount point a discovered recording sits under, for messages."""
    for root in MOUNT_ROOTS:
        try:
            return root / src.relative_to(root).parts[0]
        except (ValueError, IndexError):
            continue
    return src.parent


def removable_device(path, sysfs="/sys", device=None):
    """Whether `path` sits on a removable block device (a USB recorder): True, False,
    or None when sysfs cannot say. Only recordings on removable drives are purged."""
    try:
        if device is None:
            device = os.stat(path).st_dev
        node = (Path(sysfs) / "dev" / "block" / f"{os.major(device)}:{os.minor(device)}").resolve()
    except OSError:
        return None
    for candidate in (node, node.parent):  # a partition's flag lives on its disk
        flag = candidate / "removable"
        if flag.is_file():
            try:
                if flag.read_text(encoding="utf-8").strip() == "1":
                    return True
                # The kernel never sets the flag for a card slot (mmcblk): there
                # the card's type tells an SD card from the soldered-in eMMC.
                if candidate.name.startswith("mmcblk"):
                    kind = (candidate / "device" / "type").read_text(encoding="utf-8").strip()
                    return kind == "SD"
                return False
            except OSError:
                return None
    return None


def scan_mount(mount, max_depth=MAX_DEPTH):
    """Audio directly inside a RECORDER_DIR folder on one mounted drive, looking at
    most max_depth levels down and skipping hidden and system folders."""
    found = []
    pending = [(Path(mount), 0)]
    while pending:
        directory, depth = pending.pop()
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            if (depth < max_depth and not entry.name.startswith(".")
                                    and entry.name not in SKIP_DIRS):
                                pending.append((Path(entry.path), depth + 1))
                        elif (entry.is_file(follow_symlinks=False)
                                and directory.name == RECORDER_DIR
                                and not entry.name.startswith(".")  # macOS ._name.wav shadows
                                and Path(entry.name).suffix.lstrip(".").lower() in EXTS
                                and entry.stat(follow_symlinks=False).st_size > 4096
                                and usable_name(entry.name)):
                            found.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return sorted(found)


def find_watch_candidates():
    """Discover audio anywhere inside the explicitly configured watch folders."""
    found = []
    excluded = [ARCHIVE.resolve(), QUEUE.resolve()]
    for root in WATCH_DIRS:
        if not root.is_dir():
            continue
        try:
            entries = sorted(root.rglob("*"))
        except (PermissionError, OSError):
            continue
        for path in entries:
            try:
                relative_parts = path.relative_to(root).parts
                if any(part.startswith(".") for part in relative_parts):
                    continue  # sync tools keep partial downloads in dot-files
                if path.is_symlink() or not path.is_file():
                    continue
                if path.suffix.lstrip(".").lower() not in EXTS:
                    continue
                if path.stat().st_size <= 4096:
                    continue
                if not usable_name(path.name):
                    continue
                resolved = path.resolve()
                if any(resolved == item or item in resolved.parents
                       for item in excluded):
                    continue  # never re-import our own archive or queue
            except OSError:
                continue
            found.append(path)
    return found


def archive_path_for(src):
    timestamp = datetime.fromtimestamp(src.stat().st_mtime)
    directory = ARCHIVE / f"{timestamp:%Y}" / f"{timestamp:%m}" / f"{timestamp:%d}"
    directory.mkdir(parents=True, exist_ok=True)
    stem = archive_stem(src.stem)
    destination = directory / f"{timestamp:%Y%m%d-%H%M%S}_{stem}{src.suffix.lower()}"
    number = 1
    while destination.exists():
        destination = directory / f"{timestamp:%Y%m%d-%H%M%S}_{stem}_{number}{src.suffix.lower()}"
        number += 1
    return destination


# A file name may be 255 bytes long. The archive adds a time in front, and the
# transcript files and the half-made copy add up to 30 bytes behind
# (".accurate.complete.json", "_12", ".partial"): a longer original name was
# skipped on every cycle, with only a line in the log to say so.
STEM_BYTES = 180


def archive_stem(stem):
    """The original name, cut to a length the archive can always store."""
    raw = stem.encode("utf-8", "surrogateescape")
    if len(raw) <= STEM_BYTES:
        return stem
    return raw[:STEM_BYTES].decode("utf-8", "ignore").rstrip() or "recording"


PARTIAL_SUFFIX = ".partial"
# Only names this script gives its own copies ("20261206-090000_name.wav.partial")
# are swept, never some other file that happens to end in .partial.
PARTIAL_NAME = re.compile(r"^\d{8}-\d{6}_.*" + re.escape(PARTIAL_SUFFIX) + "$", re.S)


def archive_from_source(src, digest):
    """Copy a recording into the archive, checksum it, and make it durable.

    The copy is written under a temporary name and moved to its final name only
    once verified and flushed, so an unplugged drive or a full disk never leaves
    a truncated file under a real recording's name. Returns the archived path,
    or None when the copy failed verification; raises OSError when the copy
    itself failed (nothing is left behind).
    """
    destination = archive_path_for(src)
    partial = destination.with_name(destination.name + PARTIAL_SUFFIX)
    log(f"  copy {src.name} -> {destination.name}")
    try:
        shutil.copy2(src, partial)
        partial.chmod(0o600)
        if sha256(partial) != digest:
            log("  !! checksum mismatch, discarding copy")
            partial.unlink(missing_ok=True)
            return None
        sync_file_and_parent(partial)
        os.replace(partial, destination)
        sync_directory(destination.parent)
    except OSError:
        partial.unlink(missing_ok=True)
        raise
    return destination


def sweep_partials():
    """Remove copies a crashed or unplugged earlier cycle left half-written."""
    removed = 0
    try:
        for leftover in ARCHIVE.rglob(f"*{PARTIAL_SUFFIX}"):
            if PARTIAL_NAME.match(leftover.name) and leftover.is_file():
                leftover.unlink(missing_ok=True)
                removed += 1
    except OSError:
        pass
    if removed:
        log(f"Removed {removed} partial copy(ies) left by an interrupted cycle.")


def ensure_queued(archived):
    """Create or validate the queue symlink for an archived recording."""
    link = QUEUE / archived.name
    if link.is_symlink():
        if link.resolve() == archived.resolve():
            return True
        if link.exists():
            return False
        link.unlink()  # stale dangling entry may be replaced safely
    elif link.exists():
        return False
    os.symlink(archived, link)
    sync_directory(QUEUE)
    return True


def main():
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    QUEUE.mkdir(parents=True, exist_ok=True)
    con = init_db()
    try:
        write_progress(active=False, phase="Scanning for recordings", detected_files=0,
                       imported_files=0, files_completed=0)
        sweep_partials()
        candidates = find_candidates()
        watched = find_watch_candidates()
        if not candidates and not watched:
            log("No new audio found on removable media or watched folders.")
            write_progress(active=False, phase="No recordings found")
            return 0

        log(f"Found {len(candidates)} audio file(s) on mounted media"
            f" and {len(watched)} in watched folders.")
        # Purging is for the recorder only: a backup disk or a network share
        # mounted under the same roots keeps everything, whatever PURGE_DEVICE says.
        purgeable = set()
        kept_drives = set()
        if PURGE:
            for src in candidates:
                if removable_device(src) is True:
                    purgeable.add(src)
                else:
                    drive = drive_of(src)
                    if drive not in kept_drives:
                        kept_drives.add(drive)
                        log(f"  {drive}: not a removable drive, its recordings are imported but never purged")
        imported = 0
        init_source_cache(con)
        fresh = [src for src in candidates + watched
                 if not already_done(con, src, PURGE and src in purgeable)]
        known = len(candidates) + len(watched) - len(fresh)
        if known:
            log(f"  {known} already imported and transcribed (unchanged since last checked).")
        steady = settled(fresh)
        for src in fresh:
            if src not in steady:
                log(f"  wait {src.name} (still changing)")
                continue
            mark = fingerprint(src)
            try:
                digest = sha256(src)
            except OSError as exc:
                log(f"  SKIP {src.name}: {exc}")
                continue
            remember_source(con, src, mark, digest)
            seen = con.execute(
                "SELECT archived_to, transcribed FROM seen WHERE sha256=?", (digest,)
            ).fetchone()
            if seen:
                log(f"  dup  {src.name}")
                queue_ready = bool(seen[1])
                verified = False
                if PURGE or not queue_ready:
                    archived = Path(seen[0]) if seen[0] else None
                    try:
                        verified = archived is not None and archived.is_file() \
                            and (compressed_copy(con, digest, archived)
                                 or sha256(archived) == digest)
                    except OSError:
                        verified = False
                    if verified and not queue_ready:
                        queue_ready = ensure_queued(archived)
                        if queue_ready:
                            log("       pending archive is queued")
                    elif not queue_ready:
                        # Lost/corrupt archive but the source is still on
                        # the device: restore it. Purge waits for a later
                        # run's re-verification, so `verified` stays False.
                        try:
                            restored = archive_from_source(src, digest)
                        except OSError as exc:
                            log(f"  SKIP {src.name}: copy failed ({exc})")
                            continue
                        if restored is not None:
                            con.execute(
                                "UPDATE seen SET archived_to=?, bytes=?, "
                                "imported_at=? WHERE sha256=?",
                                (str(restored), restored.stat().st_size,
                                 datetime.now().isoformat(timespec="seconds"),
                                 digest),
                            )
                            con.commit()
                            queue_ready = ensure_queued(restored)
                            if queue_ready:
                                log("       re-archived lost duplicate "
                                    "from source")
                            else:
                                log(f"  !! queue name conflict for "
                                    f"{restored.name}: not queued")
                if PURGE and src not in purgeable:
                    log("       kept: only recordings on a removable drive are purged")
                elif PURGE:
                    if verified and queue_ready:
                        src.unlink(missing_ok=True)
                        log("       purged duplicate after archive verification")
                    else:
                        log("       NOT purged: archive or pending queue is unverified")
                continue

            try:
                destination = archive_from_source(src, digest)
            except OSError as exc:
                log(f"  SKIP {src.name}: copy failed ({exc})")
                continue
            if destination is None:
                continue
            con.execute(
                "INSERT INTO seen (sha256, orig_name, archived_to, bytes, imported_at) "
                "VALUES (?,?,?,?,?)",
                (digest, src.name, str(destination), destination.stat().st_size,
                 datetime.now().isoformat(timespec="seconds")),
            )
            con.commit()
            if not ensure_queued(destination):
                log(f"  !! queue name conflict for {destination.name}: "
                    "not queued, source kept")
                continue
            imported += 1
            if PURGE and src not in purgeable:
                log("       kept: only recordings on a removable drive are purged")
            elif PURGE:
                try:
                    src.unlink()
                    log("       purged from recorder")
                except OSError as exc:
                    log(f"       purge failed: {exc}")

        # A recording set aside after repeated failures is not work for this
        # cycle: counting it would open the progress window every minute.
        queued = sum(1 for path in QUEUE.iterdir()
                     if (path.is_file() or path.is_symlink())
                     and path.suffix.lstrip(".").lower() in EXTS | {"opus"}
                     and not set_aside(path.resolve()))
        log(f"Imported {imported} new file(s).")
        write_progress(active=bool(queued), phase="Queued for transcription",
                       detected_files=len(candidates) + len(watched),
                       imported_files=imported,
                       total_files=queued, files_completed=0)
        return 0
    finally:
        con.close()


if __name__ == "__main__":
    sys.exit(main())
