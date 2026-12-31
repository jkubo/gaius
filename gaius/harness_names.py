"""Which harness a stored row belongs to, when all it has is a session id.

Two writers cannot say it themselves: the root-owned gates write only the session id into their spool,
and a gaius of another version may scan Claude's transcripts. So the session is looked up where each
harness keeps its own: its file or folder is the proof. No proof, no name.
"""

import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path

HARNESSES = ("claude", "codex", "grok", "opencode", "agy")
"""The five harnesses Gaius officially supports, in one fixed order."""

AGENT_ENV = (
    "CLAUDECODE", "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID", "CODEX_SESSION_ID",
    "GROK_AGENT", "GROK_SESSION_ID",
    "OPENCODE_SESSION_ID",
    "ANTIGRAVITY_AGENT", "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID",
)

FULL = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
SHORT = re.compile(r"[0-9a-f]{8}")              # one gate stores only the first 8 characters
OPENCODE = re.compile(r"ses_[0-9A-Za-z]{26}")   # nobody else forms an id like this


def _roots(var: str, folder: str) -> list[Path]:
    own, other = Path.home() / folder, os.environ.get(var)
    return [own] + ([Path(other)] if other and Path(other) != own else [])


def _codex_days(sid: str) -> list[str]:
    """The day folders a Codex session can be in: its id starts with the time it was made."""
    start = int(sid.replace("-", "")[:12], 16) / 1000
    if not 1.7e9 < start < time.time() + 86400:
        return []                               # a random id, not a time
    day = datetime.fromtimestamp(start)
    return [(day + timedelta(days=n)).strftime("%Y/%m/%d") for n in (-1, 0, 1)]


def _has_file(sid: str) -> set[str]:
    """The harnesses that keep a session with this id. For the first 8 characters of one only Claude
    and agy are asked: their ids are random, but those of Codex and Grok begin with the time and share them."""
    short = len(sid) == 8
    looks = {"claude": [(r / "projects", f"*/{sid}{'-*' if short else ''}.jsonl")
                        for r in _roots("CLAUDE_CONFIG_DIR", ".claude")],
             "agy": [(Path.home() / ".gemini/antigravity-cli/brain", f"{sid}{'-*' if short else ''}")]}
    if not short:
        looks["grok"] = [(r / "sessions", f"*/{sid}") for r in _roots("GROK_HOME", ".grok")]
        looks["codex"] = [(r / place, f"rollout-*-{sid}.jsonl") for r in _roots("CODEX_HOME", ".codex")
                          for place in [f"sessions/{d}" for d in _codex_days(sid)] + ["archived_sessions"]]
    return {kind for kind, places in looks.items() for root, pattern in places if any(root.glob(pattern))}


def of_session(sid: str, conn=None) -> str:
    """"claude", "codex", "grok", "opencode", "agy", or "" when nothing or more than one thing proves it.

    A session that keeps no file is still known when one of its tool calls was named by its payload:
    pass the telemetry connection as `conn` to ask for that too."""
    if not isinstance(sid, str):
        return ""
    if OPENCODE.fullmatch(sid):
        return "opencode"
    if not (FULL.fullmatch(sid) or SHORT.fullmatch(sid)):
        return ""
    found = _has_file(sid)
    if not found and conn is not None and FULL.fullmatch(sid):
        row = conn.execute("SELECT harness FROM tool_events WHERE session_id = ? AND harness IS NOT NULL "
                           "ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
        found = {row[0]} if row else found
    return found.pop() if len(found) == 1 else ""


def name_scan(conn, since: float) -> dict:
    """Name the rows a transcript scan wrote after `since` without saying whose they are."""
    named = {}
    for table in ("turn_fuel", "degradation_events"):
        sids = [r[0] for r in conn.execute(
            f"SELECT DISTINCT session_id FROM {table} WHERE harness IS NULL AND scanned_at > ?", (since,))]
        named[table] = 0
        for sid in sids:
            harness = of_session(sid)
            if harness:
                named[table] += conn.execute(
                    f"UPDATE {table} SET harness = ? WHERE session_id = ? AND harness IS NULL AND scanned_at > ?",
                    (harness, sid, since)).rowcount
                conn.commit()                   # one session at a time: a live hook never waits long
    return named
