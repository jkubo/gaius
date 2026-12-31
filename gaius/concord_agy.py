"""Concord roster, identity and mail checks for agy (Google Antigravity CLI).

Live agy windows hold `~/.gemini/antigravity-cli/presence/<conversation id>.lock` open from an
`agy` process of this user; unheld lock files mean nothing. Conversation status, sub-agent parent
links and workspace URIs live in `conversation_summaries.db` (opened read-only).

Title, prompt and folder are left out of roster rows on purpose (see `_read_opencode_registry`).
"""
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from gaius import _core

PROC_ROOT = Path("/proc")
_SAFE_ID = re.compile(r"[^A-Za-z0-9._-]")
_DB_TIMEOUT_SEC = 0.5


def _agy_dir() -> Path:
    return Path(os.environ.get("GAIUS_AGY_DIR") or Path.home() / ".gemini" / "antigravity-cli")


def _hooks_path() -> Path:
    return Path(os.environ.get("GAIUS_AGY_HOOKS") or Path.home() / ".gemini" / "config" / "hooks.json")


def _safe_id(sid: str) -> str:
    return _SAFE_ID.sub("_", sid)[:128]


def _held_locks(presence: Path) -> dict[str, int]:
    """{conversation_id: pid} for locks currently held by a living `agy` process of this user."""
    try:
        locks = {e.name[:-5] for e in os.scandir(presence)
                 if e.name.endswith(".lock") and len(e.name) > 5}
    except OSError:
        return {}
    if not locks:
        return {}

    prefixes = {str(presence) + "/"}
    try:
        prefixes.add(str(presence.resolve()) + "/")
    except OSError:
        pass

    uid = os.getuid()
    try:
        entries = sorted(
            (int(e.name), e) for e in os.scandir(PROC_ROOT) if e.name.isdigit()
        )
    except OSError:
        return {}

    held: dict[str, int] = {}
    for pid, entry in entries:
        try:
            if entry.stat().st_uid != uid:
                continue
        except OSError:
            continue
        pdir = PROC_ROOT / entry.name
        try:
            if (pdir / "comm").read_text().strip() != "agy":
                continue
        except OSError:
            continue
        try:
            fds = list(os.scandir(pdir / "fd"))
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(fd.path)
            except OSError:
                continue
            for prefix in prefixes:
                if target.startswith(prefix) and target.endswith(".lock"):
                    sid = target[len(prefix):-5]
                    if sid and "/" not in sid and sid in locks and sid not in held:
                        held[sid] = pid
                    break
    return held


def _row_status(row) -> str:
    waiting = row["has_waiting_steps"]
    if waiting not in (None, 0, 1, False, True):
        raise ValueError("bad has_waiting_steps")
    if waiting:
        return "waiting"
    not_idle = row["not_fully_idle"]
    if not_idle not in (None, 0, 1, False, True):
        raise ValueError("bad not_fully_idle")
    raw = row["status"]
    if raw is not None and not isinstance(raw, str):
        raise ValueError("bad status")
    if raw == "CASCADE_RUN_STATUS_RUNNING" or not_idle:
        return "busy"
    if raw == "CASCADE_RUN_STATUS_IDLE":
        return "idle"
    return "?"


def _summary_meta(agy_dir: Path, sids: list[str]) -> tuple[dict[str, str], set[str]]:
    """({sid: status}, subagent_sids) from conversation_summaries.db. Fail-soft to ({}, set())."""
    db_path = agy_dir / "conversation_summaries.db"
    if not sids or not db_path.is_file():
        return {}, set()
    statuses: dict[str, str] = {}
    subagents: set[str] = set()
    try:
        conn = sqlite3.connect(
            f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=_DB_TIMEOUT_SEC
        )
        conn.row_factory = sqlite3.Row
        try:
            placeholders = ",".join("?" * len(sids))
            rows = conn.execute(
                "SELECT conversation_id, status, not_fully_idle, has_waiting_steps, "
                f"parent_conversation_id FROM conversation_summaries "
                f"WHERE conversation_id IN ({placeholders})",
                tuple(sids),
            ).fetchall()
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return {}, set()

    for row in rows:
        try:
            cid = row["conversation_id"]
            if not isinstance(cid, str) or not cid:
                continue
            parent = row["parent_conversation_id"]
            if parent is not None and not isinstance(parent, str):
                continue
            if parent:
                subagents.add(cid)
                continue
            statuses[cid] = _row_status(row)
        except Exception:
            continue
    return statuses, subagents


def read_registry() -> list[dict]:
    """Live top-level agy conversations as concord roster rows."""
    agy_dir = _agy_dir()
    held = _held_locks(agy_dir / "presence")
    if not held:
        return []
    statuses, subagents = _summary_meta(agy_dir, list(held))
    out = []
    for sid, pid in held.items():
        if sid in subagents:
            continue
        out.append({
            "pid": pid,
            "sessionId": sid,
            "name": f"agy:{sid[:8]}",
            "status": statuses.get(sid, "?"),
            "cwd": "",
            "updatedAt": "",
            "harness": "agy",
            "alive": True,
            "liveness": "pid",
        })
    return out


def root_session(sid: str) -> tuple[str, bool]:
    """Walk parent_conversation_id to the top conversation -> (root_sid, found_in_db)."""
    db_path = _agy_dir() / "conversation_summaries.db"
    if not sid or not db_path.is_file():
        return sid, False
    try:
        conn = sqlite3.connect(
            f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=_DB_TIMEOUT_SEC
        )
        conn.row_factory = sqlite3.Row
        try:
            cur, seen, found = sid, set(), False
            while cur and cur not in seen and len(seen) < 32:
                seen.add(cur)
                row = conn.execute(
                    "SELECT parent_conversation_id FROM conversation_summaries "
                    "WHERE conversation_id = ?",
                    (cur,),
                ).fetchone()
                if row is None:
                    break
                found = True
                parent = row["parent_conversation_id"]
                if not isinstance(parent, str) or not parent:
                    return cur, True
                cur = parent
            return cur, found
        finally:
            conn.close()
    except (sqlite3.Error, OSError):
        return sid, False


def _read_index_ro(agy_dir: Path) -> list[tuple[str, object, str]]:
    """Read (conversation_id, workspace_uris, parent_conversation_id) with short timeout."""
    db_path = agy_dir / "conversation_summaries.db"
    if not db_path.is_file():
        raise LookupError(f"cannot read {db_path}: file is missing")
    try:
        with closing(sqlite3.connect(
            f"{db_path.resolve().as_uri()}?mode=ro", uri=True, timeout=2
        )) as conn:
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT conversation_id, workspace_uris, parent_conversation_id "
                "FROM conversation_summaries"
            ).fetchall()
    except (sqlite3.Error, OSError, UnicodeDecodeError) as e:
        raise LookupError(f"cannot read {db_path}: {type(e).__name__}") from None
    out = []
    for row in rows:
        cid, uris, parent = row["conversation_id"], row["workspace_uris"], row["parent_conversation_id"]
        if not isinstance(cid, str) or not cid:
            raise LookupError(f"cannot read {db_path}: invalid conversation_id")
        if parent is not None and not isinstance(parent, str):
            raise LookupError(f"cannot read {db_path}: invalid parent_conversation_id")
        out.append((cid, uris, parent or ""))
    return out


def refusal(conn, sid: str) -> str:
    """Why mail to this agy session would never be delivered, or ""."""
    from gaius.parsers import (
        RetireSettingsError, _add_agy_left_out, _excluded_dirs, check_retire_settings,
    )
    if (Path.home() / ".gaius" / "agy-left-out" / _safe_id(sid)).exists():
        return "is an agy session that was left out of agent mail on purpose (~/.gaius/agy-left-out)"
    try:
        check_retire_settings(opencode=False, agy=True)
    except RetireSettingsError as e:
        return f"is an agy session, and those get no mail now: {e}"

    out: set[str] = set()
    try:
        if _core.DB_PATH.is_file():
            with closing(sqlite3.connect(
                f"{_core.DB_PATH.resolve().as_uri()}?mode=ro", uri=True, timeout=2
            )) as db:
                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name = 'left_out_sessions'"
                ).fetchone():
                    out = {r[0] for r in db.execute(
                        "SELECT uuid FROM left_out_sessions WHERE agent = 'agy'"
                    )}
        rows = _read_index_ro(_agy_dir())
    except (sqlite3.Error, OSError, LookupError) as e:
        return f"is an agy session, and those get no mail now: {e}"

    if not any(cid == sid for cid, _, _ in rows):
        return ("is an agy session, and those get no mail now: agy does not list this session "
                "(a new one is listed during its first turn)")
    unknown = _add_agy_left_out(rows, _excluded_dirs("agy"), out)
    if sid in out:
        return "is an agy session that is left out of agent mail on purpose (retire.exclude_dirs.agy)"
    if sid in unknown:
        return "is an agy session, and those get no mail now: its folder or parent cannot be read"
    return ""


def _process_start_epoch(pid: int) -> float | None:
    """Process start time in epoch seconds from /proc/stat + /proc/<pid>/stat, or None."""
    if not pid or pid <= 0:
        return None
    try:
        btime = None
        for line in (PROC_ROOT / "stat").read_text().splitlines():
            if line.startswith("btime "):
                btime = int(line.split()[1])
                break
        if btime is None:
            return None
        ticks = int((PROC_ROOT / str(int(pid)) / "stat").read_text().rpartition(")")[2].split()[19])
        clk = os.sysconf("SC_CLK_TCK")
        return btime + ticks / clk
    except (OSError, ValueError, IndexError):
        return None


def stale_hooks_warning(pid: int) -> str:
    """Warning when an agy window started before ~/.gemini/config/hooks.json was last changed."""
    hooks = _hooks_path()
    try:
        mtime = hooks.stat().st_mtime
    except OSError:
        return ""
    started = _process_start_epoch(pid)
    if started is not None and started < mtime:
        return (f"started before {hooks} was last changed: "
                "this window must be restarted to see mail")
    return ""
