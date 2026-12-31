"""Best-effort delivery counts shared by the installed hook and plugin adapters."""

import hashlib
import os
import re
import sqlite3
import stat
import time
import uuid
from contextlib import closing
from pathlib import Path


# Typed here because install.sh copies this file alone to ~/.local/bin/gaius_hook_observer.py
# and hooks load it with runpy without the gaius package. Pinned against harness_names.HARNESSES by test.
HARNESSES = ("claude", "codex", "grok", "opencode", "agy")
_OPENCODE_SID = re.compile(r"ses_[0-9A-Za-z]{26}")


def units(s):
    return len(s.encode("utf-16-le")) // 2


def harness_of(payload, env=None):
    """Who sent this hook payload: one of HARNESSES, or "" when it does not prove it.

    Only what the payload says, or a variable that carries this very session id. The mere presence
    of a variable proves nothing: a Codex started from Claude's shell inherits all of Claude's."""
    env = os.environ if env is None else env
    if not isinstance(payload, dict):
        return ""
    sid = payload.get("session_id") or payload.get("sessionId") or payload.get("conversationId")
    path = payload.get("transcript_path") or payload.get("transcriptPath")
    path = path if isinstance(path, str) else ""
    name = path.rsplit("/", 1)[-1]
    said = set()
    if any(k in payload for k in ("sessionId", "toolName", "workspaceRoot")):
        said.add("grok")        # the only one that spells them so; it sends the others' spelling too
    if payload.get("turn_id") or (name.startswith("rollout-") and name.endswith(".jsonl")):
        said.add("codex")
    if any(k in payload for k in ("conversationId", "rootConversationId", "lastUserInput", "workspacePaths")):
        said.add("agy")
    elif "/antigravity-cli/" in path:
        said.add("agy")
    if isinstance(sid, str) and sid:
        if _OPENCODE_SID.fullmatch(sid):
            said.add("opencode")
        if "/projects/" in path and name == sid + ".jsonl":
            said.add("claude")
        said.update(kind for var, kind in (
            ("CLAUDE_CODE_SESSION_ID", "claude"),
            ("CODEX_THREAD_ID", "codex"),
            ("GROK_SESSION_ID", "grok"),
            ("OPENCODE_SESSION_ID", "opencode"),
            ("ANTIGRAVITY_CONVERSATION_ID", "agy"),
        ) if env.get(var) == sid)
    return said.pop() if len(said) == 1 else ""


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
