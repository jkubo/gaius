"""Best-effort delivery counts shared by the installed hook and plugin adapters."""

import hashlib
import os
import sqlite3
import stat
import time
import uuid
from contextlib import closing
from pathlib import Path


def units(s):
    return len(s.encode("utf-16-le")) // 2


def _check_telemetry_file(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or info.st_uid != os.geteuid()):
        raise PermissionError("Telemetry requires an owned regular file with a single link")


def prepare_telemetry_db(path: Path) -> None:
    """Create privately and repair legacy SQLite modes before either writer opens.

    SQLite derives new journal/WAL/SHM permissions from the DB. The configured
    location is trusted. Leave existing parent permissions alone, as the
    override can point into a directory shared with unrelated applications.
    """
    if str(path) == ":memory:":
        return
    if not hasattr(os, "O_NOFOLLOW"):
        raise OSError("Private telemetry requires no-follow file descriptors")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for suffix in ("", "-wal", "-shm", "-journal"):
            name = path.name + suffix
            try:
                info = os.stat(name, dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                if suffix:
                    continue
            else:
                _check_telemetry_file(info)
                # Avoid opening and closing another fd on an active, private DB.
                if stat.S_IMODE(info.st_mode) == 0o600:
                    continue
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                fd = os.open(name, flags if suffix else flags | os.O_CREAT,
                             0o600, dir_fd=folder)
            except FileNotFoundError:
                if suffix:  # SQLite can remove a sidecar between stat and open.
                    continue
                raise
            try:
                _check_telemetry_file(os.fstat(fd))
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
    finally:
        os.close(folder)


# This observer lives outside "gaius inject". Its end-of-run prompt_events
# never see the timed-out calls. Keep this stdlib-only so even a broken CLI
# can report its failure. No prompt, command, exception or session text in
# these rows. A start without a finish is an interruption, not a timeout.
def _delivery_db():
    p = Path(os.environ.get("GAIUS_TELEMETRY_DB") or Path.home() / ".gaius/telemetry.db")
    prepare_telemetry_db(p)
    return sqlite3.connect(str(p), timeout=0.08, isolation_level=None)


def begin(event, harness, sid=""):
    attempt = uuid.uuid4().hex
    try:
        session_hash = hashlib.sha256(sid.encode()).hexdigest()[:24] if sid else None
    except UnicodeEncodeError:
        # An optional identifier from JSON must not block valid context.
        session_hash = None
    try:
        with closing(_delivery_db()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS hook_deliveries (
                id TEXT PRIMARY KEY, event TEXT NOT NULL, harness TEXT NOT NULL,
                session_hash TEXT, started_at REAL NOT NULL, finished_at REAL,
                elapsed_ms INTEGER, status TEXT NOT NULL, exit_code INTEGER,
                prompt_event_id INTEGER, selected_units INTEGER, inline_units INTEGER,
                context_units INTEGER, clipped INTEGER, verification_inline INTEGER
            )""")
            db.execute("""INSERT INTO hook_deliveries
                (id, event, harness, session_hash, started_at, status)
                VALUES (?, ?, ?, ?, ?, 'started')""",
                       (attempt, event, harness, session_hash, time.time()))
        return attempt
    except (OSError, sqlite3.Error):
        return ""


def finish(attempt, status, rc, selected=0, inline=0, context="", clipped=False, verified=False):
    if not attempt:
        return
    end = time.time()
    try:
        with closing(_delivery_db()) as db:
            db.execute("""UPDATE hook_deliveries SET finished_at = ?,
                elapsed_ms = MAX(0, CAST(ROUND((? - started_at) * 1000) AS INTEGER)),
                status = ?, exit_code = ?, selected_units = ?, inline_units = ?,
                context_units = ?, clipped = ?, verification_inline = ?
                WHERE id = ? AND finished_at IS NULL""",
                       (end, end, status, rc, selected, inline, units(context),
                        int(clipped), int(verified), attempt))
    except (OSError, sqlite3.Error):
        pass
