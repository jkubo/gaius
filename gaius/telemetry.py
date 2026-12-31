"""gaius telemetry — lightweight event logging for injection quality monitoring.

Event types:
  - prompt_events: retrieval decisions, including startup and direct CLI invocations
  - hook_deliveries: outer hook attempts and emitted context (owned by gaius-hook-emit)
  - enforcement_events: every PreToolUse hard-enforce check
  - session_summaries: aggregated at session stop
  - session_profiles: one row per session with kub0.profile.sha256 (BA-6)
  - tool_events: every tool call (gaius-observe Pre/PostToolUse hooks + MCP
    tool decorator) — args stored only as sha256 hash + redacted compact
    summary; pre/post rows pair on (session_id, args_sha256) and carry
    file-state + tool_response hashes (BA-1, 2026-08-13). A `fail` row
    (PostToolUseFailure) carries the exit code and a short error kind, never
    the error text. Read them with `gaius actions`. `level` 1 (or empty) is a call the
    harness made, 2 a command inside one: every count uses level 1. Rows with
    source='store' come from a harness's own session files, not from a hook
  - refusals, refusal_coverage: calls that something said no to, written from the
    session files by gaius_praetorium.harness_rows

`harness` names who a row is about: claude, codex, grok, opencode or agy. Empty means nobody could prove
it, never "probably Claude". A hook's payload says it (hook_observer.harness_of); for a line of the
spool, which has only a session id, gaius.harness_names looks the session up.

DB lives at ~/.gaius/telemetry.db (separate from facts.db — no schema coupling).
GAIUS_TELEMETRY_DB env var overrides the path (tests / sandboxes).

Enforcement spool (2026-10-06): the managed PreToolUse gates (gaius-hard-enforce,
gaius-worker-tier-guard) no longer import this module: doing so ran user-tree code before
the gate decided. They append one JSON line per event to
~/.gaius/spool/enforcement_events.jsonl (GAIUS_ENFORCEMENT_SPOOL overrides, reader side only)
and ingest_enforcement_spool() moves the lines into enforcement_events. It runs from every
gaius-observe call (`tool-event`), before get_summary()/get_violations(), and on demand:
`python3 -m gaius.telemetry ingest-enforcement`.
"""

import hashlib
import json
import os
import re
import sqlite3
import time
from pathlib import Path

# No cycle: gaius/__init__ loads _core (and with it extract) before this body
# runs, and extract imports nothing from telemetry.
from gaius.extract import RE_AWS_SECRET_ACCESS_KEY, RE_SECRET_PREFIX
from gaius.harness_names import HARNESSES
from gaius.hook_observer import harness_of, prepare_telemetry_db

_DB_PATH = Path(os.environ.get("GAIUS_TELEMETRY_DB") or (Path.home() / ".gaius" / "telemetry.db"))
_SPOOL_PATH = Path(os.environ.get("GAIUS_ENFORCEMENT_SPOOL")
                   or (Path.home() / ".gaius" / "spool" / "enforcement_events.jsonl"))
_SPOOL_COLS = ("ts", "session_id", "command_hash", "check_name", "result", "skill", "message")
_conn = None
_BA1_COLS_OK = True   # set by _init_schema; False => the _ADDED_COLS migration didn't land
# tool_events columns newer than the first schema: BA-1 (2026-08-13), then failures and the
# harness that made the call (2026-12-28).
_ADDED_COLS = {"state_sha256": "TEXT", "result_sha256": "TEXT", "call_id": "TEXT",
               "exit_code": "INTEGER", "error_kind": "TEXT", "harness": "TEXT",
               "level": "INTEGER"}
_HARNESS_COLS_OK = set()   # of prompt_events, enforcement_events: those that have the column


def _get_conn() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        prepare_telemetry_db(_DB_PATH)
        _conn = sqlite3.connect(str(_DB_PATH), timeout=5)
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _init_schema(_conn)
    return _conn


def _init_schema(conn: sqlite3.Connection):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS prompt_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,                     -- unix timestamp
            session_id TEXT,
            prompt_hash TEXT,                     -- sha256[:12] of raw prompt
            prompt_len INTEGER,                   -- raw character count
            terms_raw INTEGER,                    -- word count before stop filter
            terms_filtered INTEGER,               -- word count after stop filter
            skip_reason TEXT,                     -- null=injected, 'short','dedup','slash','no_match','timeout','error'
            entries_injected INTEGER DEFAULT 0,
            memory_files_injected INTEGER DEFAULT 0,
            memory_types TEXT,                    -- JSON: {"Feedback":1,"Domain":1}
            tokens_used INTEGER DEFAULT 0,
            budget INTEGER DEFAULT 0,
            top_cosine REAL,                      -- highest cosine in injected set
            active_skill TEXT,                    -- skill active at prompt time
            harness TEXT                          -- claude | codex | grok | opencode | agy; NULL = unknown
        );

        CREATE TABLE IF NOT EXISTS enforcement_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            session_id TEXT,
            command_hash TEXT,                    -- sha256[:16] of command
            check_name TEXT,                     -- which rule matched
            result TEXT,                         -- 'allow','block','bypass','soft_deny'
            skill TEXT,                          -- active skill (for bypass audit)
            message TEXT,                        -- block message shown to agent
            harness TEXT                         -- as in prompt_events
        );

        CREATE TABLE IF NOT EXISTS injection_facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            session_id TEXT,
            prompt_hash TEXT,
            fact_key TEXT,                        -- links to facts.fact_key
            score REAL,
            priority REAL,
            cosine REAL,
            source TEXT                          -- 'corpus','memory_feedback','memory_domain','memory_project'
        );

        CREATE TABLE IF NOT EXISTS skill_injections (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts INTEGER NOT NULL,                  -- unix timestamp
            session_id TEXT,
            skill TEXT,                           -- skill name
            gate TEXT,                            -- skill gate (always/mandate/hard/reference)
            score REAL                            -- per-token score at injection time (nullable)
        );

        CREATE TABLE IF NOT EXISTS tool_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,                     -- unix timestamp
            session_id TEXT,
            tool_name TEXT,                       -- Bash, Edit, gaius_search, ...
            args_sha256 TEXT,                     -- sha256 of full canonical-JSON tool_input (pre-redaction)
            args_redacted TEXT,                   -- compact redacted summary of tool_input
            source TEXT DEFAULT 'hook',           -- 'hook' (gaius-observe) | 'mcp' (mcp_server decorator)
                                                  -- | 'store' (read from the harness's session files)
            event TEXT DEFAULT 'pre',             -- 'pre','post','fail'
            project TEXT,                         -- project hash (sha256(git remote)[:12], from gaius-observe)
            state_sha256 TEXT,                    -- sha256 of file at tool_input.file_path/notebook_path
                                                  -- (pre=before, post=after; 'absent'/'over-cap:<bytes>' sentinels)
            result_sha256 TEXT,                   -- sha256 of canonical-JSON tool_response (post rows)
            call_id TEXT,                         -- harness tool_use_id when provided — exact pre<->post pairing
                                                  -- (falls back to (session_id, args_sha256) join when NULL)
            exit_code INTEGER,                    -- as the harness reported it; NULL = not reported, never "0"
            error_kind TEXT,                      -- fail rows: exit | interrupted | tool_error
            harness TEXT,                         -- as in prompt_events
            level INTEGER                         -- 1 or NULL = the harness's call, 2 = a command inside it
        );

        CREATE TABLE IF NOT EXISTS refusals (
            harness TEXT NOT NULL,
            session_id TEXT NOT NULL,
            ref TEXT NOT NULL,                    -- call id, or 'turn:<n>' when no call is named
            ts REAL NOT NULL,
            refusal TEXT NOT NULL,                -- guard | policy | person | model
            rule TEXT,
            UNIQUE (harness, session_id, ref, refusal, ts)
        );

        -- A sort without an example nobody has seen: its count is "unknown", never 0.
        CREATE TABLE IF NOT EXISTS refusal_coverage (
            harness TEXT NOT NULL,
            refusal TEXT NOT NULL,
            scanned_at REAL NOT NULL,             -- last complete scan of this harness
            results_read INTEGER NOT NULL,        -- results its stored sessions hold
            example_seen INTEGER NOT NULL,        -- 1 = a real example is kept as a test
            PRIMARY KEY (harness, refusal)
        );

        CREATE TABLE IF NOT EXISTS coaching_tips (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tip_key TEXT UNIQUE NOT NULL,         -- e.g. 'short_prompt', 'no_domain_terms'
            title TEXT NOT NULL,
            body TEXT NOT NULL,                   -- markdown guidance
            category TEXT NOT NULL,              -- 'prompt','injection','enforcement'
            severity TEXT DEFAULT 'info'          -- 'info','warning','action'
        );

        CREATE INDEX IF NOT EXISTS idx_prompt_ts ON prompt_events(ts);
        CREATE INDEX IF NOT EXISTS idx_prompt_session ON prompt_events(session_id);
        CREATE INDEX IF NOT EXISTS idx_enforce_ts ON enforcement_events(ts);
        CREATE INDEX IF NOT EXISTS idx_injfact_key ON injection_facts(fact_key);
        CREATE INDEX IF NOT EXISTS idx_injfact_prompt ON injection_facts(prompt_hash);
        CREATE INDEX IF NOT EXISTS idx_skillinj_ts ON skill_injections(ts);
        CREATE INDEX IF NOT EXISTS idx_skillinj_skill ON skill_injections(skill);
        CREATE INDEX IF NOT EXISTS idx_toolev_ts ON tool_events(ts);
        CREATE INDEX IF NOT EXISTS idx_toolev_session ON tool_events(session_id);

        CREATE TABLE IF NOT EXISTS session_profiles (
            session_id TEXT PRIMARY KEY,
            ts REAL NOT NULL,
            profile_sha256 TEXT NOT NULL,         -- kub0.profile.sha256; digest only
            cwd TEXT,
            harness TEXT,                         -- claude | codex | grok | opencode | agy | praefectus | unknown
            model TEXT,
            source TEXT                           -- hook | wrap | cli | store (hash 'not measured')
        );
        CREATE INDEX IF NOT EXISTS idx_sessprof_ts ON session_profiles(ts);
        CREATE INDEX IF NOT EXISTS idx_sessprof_hash ON session_profiles(profile_sha256);
    """)
    # Additive migration (2026-08-13 BA-1): CREATE TABLE IF NOT EXISTS above is
    # a no-op on a pre-existing DB, so new tool_events columns must be ALTERed
    # in. ADD COLUMN is metadata-only in SQLite — instant even on 45k+ rows;
    # old rows read NULL ("state not captured then"). OperationalError is
    # usually a concurrent hook process winning the ALTER race, but it can also
    # be a locked/readonly DB — so the post-check below decides, never the
    # exception: if the columns still aren't there, INSERTs degrade to the
    # legacy column list rather than silently dropping every row for the life
    # of a cached connection (the long-lived MCP server never re-inits).
    global _BA1_COLS_OK
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tool_events)").fetchall()}
    for col, kind in _ADDED_COLS.items():
        if col not in cols:
            try:
                conn.execute(f"ALTER TABLE tool_events ADD COLUMN {col} {kind}")
            except sqlite3.OperationalError:
                pass
    cols = {r[1] for r in conn.execute("PRAGMA table_info(tool_events)").fetchall()}
    _BA1_COLS_OK = set(_ADDED_COLS) <= cols
    for table in ("prompt_events", "enforcement_events"):
        for attempt in (1, 2):
            if any(r[1] == "harness" for r in conn.execute(f"PRAGMA table_info({table})")):
                _HARNESS_COLS_OK.add(table)
                break
            _HARNESS_COLS_OK.discard(table)
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN harness TEXT")
            except sqlite3.OperationalError:
                pass  # the second look decides, as above
    # Seed coaching tips if empty
    count = conn.execute("SELECT COUNT(*) FROM coaching_tips").fetchone()[0]
    if count == 0:
        _seed_coaching_tips(conn)
    conn.commit()


def _seed_coaching_tips(conn: sqlite3.Connection):
    tips = [
        # Prompt quality
        ("short_prompt", "Prompts under 30 characters rarely trigger useful injection",
         "Gaius needs semantic signal to find relevant context. Short prompts like "
         "\"fix it\" or \"what's next\" produce zero BM25 matches.\n\n"
         "**Try instead:** Include the subsystem, symptom, or goal — "
         "\"fix storage split-brain on node-01\" gives gaius 4 useful search terms.",
         "prompt", "info"),

        ("no_terms_after_filter", "All meaningful words were filtered as stop words",
         "After removing common English words, your prompt had zero search terms. "
         "This means gaius couldn't find relevant context to inject.\n\n"
         "**Tip:** Use specific technical terms — service names, error messages, "
         "component names. \"Deploy oauth2 proxy on prod\" has 4 useful terms; "
         "\"set up the new thing\" has zero.",
         "prompt", "warning"),

        ("low_diversity", "You've been asking similar prompts — injection is repetitive",
         "When the same terms appear across multiple prompts, gaius injects the same "
         "facts repeatedly. This wastes context budget on stale information.\n\n"
         "**Tip:** If you're deep in a debugging session, try rephrasing with the "
         "specific error or symptom instead of repeating the general topic.",
         "prompt", "info"),

        ("vague_intent", "Prompts without clear intent produce scattered injection",
         "Questions like \"anything else?\" or \"what should I do?\" don't give gaius "
         "enough signal to find relevant context.\n\n"
         "**Distillation technique:** Before prompting, ask yourself: *What specific "
         "system/component am I working on? What's the symptom or goal?* Then include "
         "those terms. This trains you to frame problems precisely — a skill that "
         "improves both AI collaboration and human communication.",
         "prompt", "info"),

        # Injection quality
        ("budget_underutilized", "Less than 30% of injection budget was used",
         "The injection pipeline found very few relevant facts for your prompt. "
         "This often means the corpus lacks coverage for your current topic.\n\n"
         "**Action:** After resolving this task, consider whether key learnings "
         "should be distilled into a domain file or feedback entry. The memory "
         "system improves when sessions close the loop.",
         "injection", "info"),

        ("no_domain_file", "No domain file matched — deep context unavailable",
         "Domain files contain the richest context (architecture, gotchas, patterns) "
         "but none matched your prompt above the cosine similarity threshold.\n\n"
         "**Tip:** If you're working in a specific subsystem (storage, networking, "
         "security), mention it by name. \"DRBD\" triggers storage.md; \"oauth2\" "
         "triggers services.md. The model name matters more than the description.",
         "injection", "warning"),

        ("stale_facts_dominant", "Most injected facts are >14 days old",
         "The injected context is mostly from older sessions. Recent work may have "
         "changed the landscape without updating the corpus.\n\n"
         "**Distillation technique:** At the end of significant sessions, spend 30 "
         "seconds on what surprised you. If you discovered a gotcha, workaround, or "
         "architectural decision — that's a memory candidate. Say \"remember: X\" "
         "and the system will capture it.",
         "injection", "info"),

        ("memory_budget_exhausted", "Memory files consumed >80% of injection budget",
         "Feedback and domain files used most of the token budget, leaving little "
         "room for corpus facts. This happens when many HARD GATE rules match.\n\n"
         "**This is usually correct behavior** — safety rails should take priority. "
         "If the rules feel excessive, review them at /gaius and consider whether "
         "any are stale or overly broad.",
         "injection", "info"),

        # Enforcement
        ("hard_gate_fired", "A HARD GATE rule was injected for this session",
         "A safety rule was surfaced because your prompt matched its trigger pattern. "
         "These rules exist because previous sessions caused real incidents.\n\n"
         "**The rule is context, not restriction.** Read it to understand *why* the "
         "gate exists. If the rule no longer applies, tell the system to forget it.",
         "enforcement", "info"),

        ("violation_detected", "The model acted contrary to an injected HARD GATE",
         "A safety rule was injected but the model's action violated it. This is "
         "logged for review.\n\n"
         "**Action:** Review the violation at /gaius under Enforcement. Determine "
         "if the rule needs strengthening (add to gaius-hard-enforce hook for exit-2 "
         "blocking) or if the model's action was actually correct (update the rule).",
         "enforcement", "action"),

        ("enforcement_bypass", "A hard-enforce block was bypassed",
         "The gaius-hard-enforce hook detected a blocked pattern but the operation "
         "proceeded anyway. This can happen via indirect execution (Write + bash) "
         "or skill-based bypass.\n\n"
         "**Action:** Review whether the bypass was legitimate (skill-authorized) "
         "or represents a gap in enforcement coverage.",
         "enforcement", "action"),

        ("rule_never_fires", "A HARD GATE rule hasn't matched any prompt in 30+ days",
         "Rules that never fire may be stale (the condition no longer applies) or "
         "too narrowly scoped (the trigger pattern doesn't match real prompts).\n\n"
         "**Action:** Review the rule. If the underlying risk still exists, widen "
         "the trigger. If the risk is resolved, retire the rule.",
         "enforcement", "warning"),
    ]
    conn.executemany(
        "INSERT INTO coaching_tips (tip_key, title, body, category, severity) VALUES (?, ?, ?, ?, ?)",
        tips
    )


def init_store_index(conn: sqlite3.Connection):
    """One call and one result per call from the session files, however often they are read.

    `post` and `fail` share the second index: a call has one result, the first. Rows from hooks
    are outside both. Only the sink calls this, never a hook: building an index reads the whole
    table once."""
    for name, event in (("call", "="), ("result", "<>")):
        conn.execute(
            f"CREATE UNIQUE INDEX IF NOT EXISTS idx_toolev_store_{name} "
            "ON tool_events(harness, session_id, call_id) "
            f"WHERE source = 'store' AND event {event} 'pre'")


# ── Public API ────────────────────────────────────────────────────────────────

def _harness_col(table: str, harness: str) -> tuple[str, str, tuple]:
    """(column, placeholder, value) to append to an INSERT; empty when there is nothing to say."""
    if harness in HARNESSES and table in _HARNESS_COLS_OK:
        return ", harness", ", ?", (harness,)
    return "", "", ()


def log_prompt_event(
    session_id: str,
    prompt_hash: str,
    prompt_len: int,
    terms_raw: int,
    terms_filtered: int,
    skip_reason: str | None = None,
    entries_injected: int = 0,
    memory_files_injected: int = 0,
    memory_types: dict | None = None,
    tokens_used: int = 0,
    budget: int = 0,
    top_cosine: float | None = None,
    active_skill: str = "",
    harness: str = "",
):
    conn = _get_conn()
    col, mark, value = _harness_col("prompt_events", harness)
    row = conn.execute(
        f"""INSERT INTO prompt_events
           (ts, session_id, prompt_hash, prompt_len, terms_raw, terms_filtered,
            skip_reason, entries_injected, memory_files_injected, memory_types,
            tokens_used, budget, top_cosine, active_skill{col})
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?{mark})""",
        (time.time(), session_id, prompt_hash, prompt_len, terms_raw, terms_filtered,
         skip_reason, entries_injected, memory_files_injected,
         json.dumps(memory_types) if memory_types else None,
         tokens_used, budget, top_cosine, active_skill, *value)
    )
    # The parent knows what fit in the envelope. Join its row without
    # extending prompt_events or matching repeated prompts by hash/time.
    attempt = os.environ.get("GAIUS_DELIVERY_ID")
    if attempt:
        try:
            conn.execute("""UPDATE hook_deliveries SET prompt_event_id = ?
                WHERE id = ? AND finished_at IS NULL AND prompt_event_id IS NULL""",
                         (row.lastrowid, attempt))
        except sqlite3.Error:
            pass  # older or unavailable observer, keep the retrieval record
    conn.commit()
    return row.lastrowid


def log_enforcement_event(
    session_id: str,
    command_hash: str,
    check_name: str,
    result: str,
    skill: str = "",
    message: str = "",
    harness: str = "",
):
    conn = _get_conn()
    col, mark, value = _harness_col("enforcement_events", harness)
    conn.execute(
        f"""INSERT INTO enforcement_events
           (ts, session_id, command_hash, check_name, result, skill, message{col})
           VALUES (?, ?, ?, ?, ?, ?, ?{mark})""",
        (time.time(), session_id, command_hash, check_name, result, skill, message, *value)
    )
    conn.commit()


def _name_rows(conn, first: int, last: int, sids: set, known: dict | None):
    """Name the stored lines first..last by their session. A name is an extra: whatever fails here,
    the rows are in the store already and must not go back into the spool."""
    try:
        from gaius.harness_names import of_session
        names = [((known or {}).get(sid) or of_session(sid, conn), sid) for sid in sids if sid]
        conn.executemany(
            "UPDATE enforcement_events SET harness = ? "
            "WHERE rowid BETWEEN ? AND ? AND session_id = ? AND harness IS NULL",
            [(name, first, last, sid) for name, sid in names if name])
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass


def ingest_enforcement_spool(path: Path | None = None, known: dict | None = None) -> int:
    """Move spooled enforcement events into enforcement_events; returns rows ingested.

    The gates do not say which harness asked them, so it is looked up by session id, after the rows
    are stored: that takes time, and a stop meanwhile costs the name and not the row. `known` holds
    the ids the caller can name already.

    The spool is the hooks' append-only hand-off (see the module docstring). Writers append
    one whole line under flock(LOCK_EX); this takes the same lock only long enough to read
    and truncate, so a hook never waits on the database. Lines that are not a JSON object
    with a numeric ts are dropped. If the insert fails, the lines are appended back so the
    next run retries them. Never follows a symlink at the spool path; a non-regular file
    there is ignored.
    """
    import fcntl
    import stat as _st

    p = Path(path) if path is not None else _SPOOL_PATH
    try:
        fd = os.open(str(p), os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return 0
    data = b""
    try:
        st = os.fstat(fd)
        if not _st.S_ISREG(st.st_mode) or st.st_size == 0:
            return 0
        for _ in range(200):  # ~2s, then leave it for the next run
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.01)
        else:
            return 0
        chunks = []
        os.lseek(fd, 0, os.SEEK_SET)
        while True:
            b = os.read(fd, 1 << 20)
            if not b:
                break
            chunks.append(b)
        data = b"".join(chunks)
        os.ftruncate(fd, 0)
    except OSError:
        return 0
    finally:
        os.close(fd)

    rows = []
    for raw in data.split(b"\n"):
        if not raw.strip():
            continue
        try:
            rec = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        if not isinstance(rec, dict) or not isinstance(rec.get("ts"), (int, float)) \
                or isinstance(rec.get("ts"), bool):
            continue
        rows.append(tuple([float(rec["ts"])] + [
            "" if rec.get(c) is None else str(rec.get(c)) for c in _SPOOL_COLS[1:]]))
    if not rows:
        return 0
    try:
        conn = _get_conn()
        conn.executemany(
            """INSERT INTO enforcement_events
               (ts, session_id, command_hash, check_name, result, skill, message)
               VALUES (?, ?, ?, ?, ?, ?, ?)""", rows)
        # One transaction, so nobody else's row is between them.
        last = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        conn.commit()
    except Exception:
        try:  # put them back for the next run; best-effort
            wfd = os.open(str(p), os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW
                          | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
            try:
                fcntl.flock(wfd, fcntl.LOCK_EX)
                os.write(wfd, data if data.endswith(b"\n") else data + b"\n")
            finally:
                os.close(wfd)
        except OSError:
            pass
        return 0
    if "enforcement_events" in _HARNESS_COLS_OK:
        _name_rows(conn, last - len(rows) + 1, last, {r[1] for r in rows}, known)
    return len(rows)


def log_injection_fact(
    session_id: str,
    prompt_hash: str,
    fact_key: str,
    score: float,
    priority: float,
    cosine: float | None = None,
    source: str = "corpus",
):
    conn = _get_conn()
    conn.execute(
        """INSERT INTO injection_facts
           (ts, session_id, prompt_hash, fact_key, score, priority, cosine, source)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (time.time(), session_id, prompt_hash, fact_key, score, priority, cosine, source)
    )
    conn.commit()


def log_skill_injection(session_id: str, skills: list):
    """Best-effort: one row per injected skill.

    `skills` is a list of skill dicts (from load_skills / cmd_inject) — each has
    at least 'name' and 'gate'; per-token score may be stashed under '_score'.
    Non-finite scores (e.g. the gate:always float('inf') sentinel) are stored as
    NULL. Mirrors the try/except pattern of log_injection_fact — a telemetry
    failure must never break injection.
    """
    import math
    try:
        conn = _get_conn()
        ts = int(time.time())
        rows = []
        for s in skills or []:
            score = s.get("_score")
            if score is not None:
                try:
                    if not math.isfinite(float(score)):
                        score = None
                    else:
                        score = float(score)
                except (TypeError, ValueError):
                    score = None
            rows.append((ts, session_id, s.get("name", ""), s.get("gate", ""), score))
        if rows:
            conn.executemany(
                "INSERT INTO skill_injections (ts, session_id, skill, gate, score) "
                "VALUES (?, ?, ?, ?, ?)",
                rows,
            )
            conn.commit()
    except Exception:
        pass  # telemetry must never break injection


# ── Tool-event capture (args hashing + redaction) ────────────────────────────
# Raw tool_input is NEVER stored: only a sha256 of the canonical JSON (for
# dedup/correlation) plus a compact redacted summary. Redaction runs known
# token/credential patterns AND sensitive-key-name masking BEFORE storage —
# when in doubt, redact.

# Chars of redacted summary kept. 600 cut 46% of a month's calls, 4,000 cuts 5% (2026-12-28,
# 52,872 calls). Only the call row needs the full command: its result row repeats the same args.
_REDACT_MAX = 4000
_REDACT_MAX_RESULT = 600
_REDACTED = "[REDACTED]"

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(token|secret|passwd|password|credential|api[_-]?key|apikey|"
    r"private[_-]?key|access[_-]?key|session[_-]?key|client[_-]?secret|"
    r"authorization|vault[_-]?pass|cookie)"
)

_REDACT_PATTERNS = [re.compile(p) for p in (
    # private key blocks (redact even if unterminated)
    r"-----BEGIN[A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END[A-Z ]*PRIVATE KEY-----|\Z)",
    r"\bgh[pousr]_[A-Za-z0-9]{8,}\b",                # GitHub classic tokens (ghp_/gho_/ghu_/ghs_/ghr_)
    r"\bgithub_pat_[A-Za-z0-9_]{20,}\b",             # GitHub fine-grained PAT
    r"\bsk-ant-[A-Za-z0-9_-]{16,}\b",                # Anthropic API keys
    r"\bsk-[A-Za-z0-9_-]{20,}\b",                    # OpenAI-style keys
    r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b",             # Slack tokens
    r"\bAKIA[0-9A-Z]{16}\b",                         # AWS access key id
    r"\btskey-[A-Za-z0-9-]{12,}\b",                  # Tailscale keys
    r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}\b",  # JWT
    r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{16,}",       # Authorization: Bearer …
    # key=value / key: value assignments — keep the key name, drop the value
    # (lookahead skips values already masked by the key-name pass). A quoted
    # value goes whole, spaces and closing quote included, up to the same quote
    # at the same escape depth: `"` or `'`, `\"` in canonical JSON, `\\\"` one
    # JSON level deeper. A quote behind a backslash is inside the value, and an
    # empty value is left alone. An unterminated or 200+ character quoted value
    # falls through to the bare form, which masks up to the next space or quote.
    r"(?i)\b(api[_-]?key|apikey|token|secret|passwd|password|client[_-]?secret|auth)\b"
    r"(?:\\*['\"])?\s*[:=]\s*"
    r"(?:(\\*)(['\"])(?!\[REDACTED\])(?:(?!(?<!\\)\2\3).){6,200}?(?<!\\)\2\3"
    r"|(?:\\*['\"])?(?!\[REDACTED\])[^\s'\",;&]{6,}(?<!\\))",
    # AWS-style secret keys (AWS_SECRET_ACCESS_KEY, MINIO_…, secretAccessKey),
    # which `\bsecret\b` above cannot see inside the underscored name. The
    # pattern lives in extract, where has_credential() drops on the same object.
    RE_AWS_SECRET_ACCESS_KEY,
)]


def _canonical_json(obj) -> str:
    """Deterministic compact JSON of a tool_input payload (sorted keys)."""
    try:
        return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, default=str)
    except Exception:
        return str(obj)


def hash_args(tool_input) -> str:
    """sha256 hex digest of the full canonical-JSON tool_input (pre-redaction)."""
    return hashlib.sha256(
        _canonical_json(tool_input).encode("utf-8", "replace")
    ).hexdigest()


def _redact_obj(obj):
    """Recursively mask values whose key name looks credential-bearing."""
    if isinstance(obj, dict):
        return {
            k: (_REDACTED if isinstance(k, str) and _SENSITIVE_KEY_RE.search(k)
                else _redact_obj(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_obj(v) for v in obj]
    return obj


def redact_text(text: str) -> str:
    """Mask every known credential shape in already-serialised text."""
    for pat in _REDACT_PATTERNS:
        text = pat.sub(
            lambda m: (m.group(1) + "=" + _REDACTED) if (m.lastindex or 0) >= 1
            else _REDACTED,
            text,
        )
    # Vendor-prefix shapes (k0orch_, k0otlp_, xai-, …): the same matcher object
    # scrub.py drops on. Plain _REDACTED, because its outer capture group would
    # make the key-keeping lambda above echo the token itself. Runs after the
    # private-key block pattern, which needs the BEGIN header intact.
    return RE_SECRET_PREFIX.sub(_REDACTED, text)


def redact_args(tool_input, limit: int | None = None) -> str:
    """Compact redacted summary of tool_input — safe to store/display."""
    limit = _REDACT_MAX if limit is None else limit
    text = redact_text(_canonical_json(_redact_obj(tool_input)))
    if len(text) > limit:
        text = text[:limit] + f"…[+{len(text) - limit} chars]"
    return text


def reported_exit_code(response) -> int | None:
    """The exit code a result envelope states in a field of its own, else None.

    Printed output is never parsed for one: a program can print anything."""
    if isinstance(response, dict):
        for key in ("exit_code", "exitCode"):
            if type(response.get(key)) is int:
                return response[key]
    return None


def classify_failure(error, interrupted=False) -> tuple[str, int | None]:
    """(error_kind, exit_code) from a PostToolUseFailure envelope.

    Claude Code opens a failed command's `error` with its own "Exit code N" line, then the
    command's output. Only that first line is read. The text itself is dropped here, because it
    can hold whatever the command printed. A Bash timeout is not a failure here: Claude Code moves
    the command to the background and returns through PostToolUse (seen live 2026-12-28)."""
    first = error.lstrip().split("\n", 1)[0] if isinstance(error, str) else ""
    m = re.match(r"Exit code (\d{1,3})\b", first)
    code = int(m.group(1)) if m else None
    if interrupted:
        return "interrupted", code
    return ("exit" if m else "tool_error"), code


def log_tool_event(
    session_id: str,
    tool_name: str,
    tool_input=None,
    source: str = "hook",
    event: str = "pre",
    project: str = "",
    state_sha256: str | None = None,
    result_sha256: str | None = None,
    call_id: str | None = None,
    exit_code: int | None = None,
    error_kind: str | None = None,
    harness: str = "",
    level: int | None = None,
):
    """Best-effort: one row per tool call (hook or MCP path).

    Stores hash + redacted summary only — never the raw args. state_sha256 is
    the on-disk file hash at hook time (pre=before, post=after — computed
    in-shell by gaius-observe); result_sha256 hashes the canonical-JSON
    tool_response on post rows. Pre↔post rows pair exactly on call_id (the
    harness tool_use_id) when provided; fallback join is (session_id,
    args_sha256) — ambiguous for repeated identical calls. Mirrors the
    try/except pattern of log_skill_injection: a telemetry failure must never
    block or fail the tool call.
    """
    try:
        args_sha256 = hash_args(tool_input)
        args_redacted = redact_args(
            tool_input, _REDACT_MAX if event == "pre" else _REDACT_MAX_RESULT)
        conn = _get_conn()
        if _BA1_COLS_OK:
            conn.execute(
                """INSERT INTO tool_events
                   (ts, session_id, tool_name, args_sha256, args_redacted, source,
                    event, project, state_sha256, result_sha256, call_id,
                    exit_code, error_kind, harness, level)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (time.time(), session_id, tool_name, args_sha256, args_redacted,
                 source, event, project, state_sha256, result_sha256, call_id,
                 exit_code, error_kind, harness if harness in HARNESSES else None, level),
            )
        else:
            # The column migration didn't land (locked/readonly DB at init) — log the
            # first-schema row rather than silently dropping every event.
            conn.execute(
                """INSERT INTO tool_events
                   (ts, session_id, tool_name, args_sha256, args_redacted, source, event, project)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (time.time(), session_id, tool_name, args_sha256, args_redacted,
                 source, event, project),
            )
        conn.commit()
    except Exception:
        pass  # telemetry must never break a tool call


def log_session_profile(
    session_id: str,
    profile_sha256: str,
    cwd: str = "",
    harness: str = "",
    model: str = "",
    source: str = "hook",
):
    """Best-effort upsert of the session's profile digest. Fail-open.

    Digest only — the canonical profile document never touches this table.
    Resume/compact SessionStart overwrites so the row tracks the live profile.
    """
    try:
        if not session_id or session_id in ("unknown", "null"):
            return
        if not profile_sha256:
            return
        conn = _get_conn()
        conn.execute(
            """INSERT INTO session_profiles
               (session_id, ts, profile_sha256, cwd, harness, model, source)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(session_id) DO UPDATE SET
                 ts=excluded.ts,
                 profile_sha256=excluded.profile_sha256,
                 cwd=excluded.cwd,
                 harness=excluded.harness,
                 model=excluded.model,
                 source=excluded.source""",
            (session_id, time.time(), profile_sha256, cwd, harness, model, source),
        )
        conn.commit()
    except Exception:
        pass


def _cli_tool_event(argv: list) -> int:
    """`python3 -m gaius.telemetry tool-event <event> [project]` — reads the
    PreToolUse hook JSON (Claude snake_case or Grok camelCase envelope) on
    stdin and logs one tool_events row. Always exits 0, prints nothing —
    called from gaius-observe, which must stay fail-open."""
    import sys
    known = {}
    try:
        event = argv[0] if argv else "pre"
        project = argv[1] if len(argv) > 1 else ""
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        own_id = payload.get("session_id") or payload.get("sessionId")
        session_id = (own_id or os.environ.get("CLAUDE_SESSION_ID")
                      or os.environ.get("GROK_SESSION_ID") or "unknown")
        tool_name = payload.get("tool_name") or payload.get("toolName") or "unknown"
        tool_input = payload.get("tool_input") if "tool_input" in payload \
            else payload.get("toolInput")
        # BA-1: file-state hash computed synchronously in-shell by gaius-observe
        # (TOCTOU — a backgrounded hash races the tool call), handed over via env.
        state_sha256 = os.environ.get("GAIUS_STATE_SHA256") or None
        # Post envelopes carry tool_response (Claude) / toolResponse (Grok);
        # hash the canonical JSON — never store the response itself.
        tool_response = payload.get("tool_response") if "tool_response" in payload \
            else payload.get("toolResponse")
        result_sha256 = hash_args(tool_response) if tool_response is not None else None
        # Exact pre<->post pairing when the harness sends a per-call id
        call_id = payload.get("tool_use_id") or payload.get("toolUseId") or None
        error_kind, exit_code = None, reported_exit_code(tool_response)
        if event == "fail":
            error_kind, exit_code = classify_failure(
                payload.get("error"), payload.get("is_interrupt") is True)
        harness = harness_of(payload)
        if harness and own_id:      # not "unknown": that is every session without an id
            known[own_id] = harness
        log_tool_event(session_id, tool_name, tool_input, harness=harness,
                       source="hook", event=event, project=project,
                       state_sha256=state_sha256, result_sha256=result_sha256,
                       call_id=call_id, exit_code=exit_code, error_kind=error_kind)
    except Exception:
        pass  # never fail the hook
    try:  # drain what the managed gates spooled; one stat when there is nothing
        ingest_enforcement_spool(known=known)
    except Exception:
        pass
    return 0


def get_summary(hours: int = 24) -> dict:
    """Aggregate telemetry for dashboard display."""
    try:
        ingest_enforcement_spool()
    except Exception:
        pass
    conn = _get_conn()
    cutoff = time.time() - hours * 3600

    # Standalone adapters historically used a one-token budget at startup.
    # The plugin can use any budget. Exclude linked SessionStart events,
    # including incomplete attempts, while retaining older databases that
    # have never run a hook. Filter NULL links before applying NOT IN.
    columns = {row[1] for row in conn.execute("PRAGMA table_info(hook_deliveries)")}
    startup_filter = ""
    if {"event", "prompt_event_id"} <= columns:
        startup_filter = """AND id NOT IN (
            SELECT prompt_event_id FROM hook_deliveries
            WHERE event='SessionStart' AND prompt_event_id IS NOT NULL
        )"""
    groups = conn.execute(
        f"""SELECT skip_reason, COUNT(*), AVG(terms_filtered),
                  AVG(entries_injected), AVG(tokens_used), AVG(budget)
           FROM prompt_events
           WHERE ts > ? AND NOT (prompt_len IS 0 AND budget IS 1)
           {startup_filter}
           GROUP BY skip_reason""", (cutoff,)
    ).fetchall()
    total = sum(row[1] for row in groups)
    skipped = [row for row in groups if row[0] is not None]
    injected, avg_terms, avg_entries, avg_tokens, avg_budget = next(
        (row[1:] for row in groups if row[0] is None), (0, 0, 0, 0, 0)
    )

    # Enforcement
    blocks = conn.execute(
        "SELECT COUNT(*) FROM enforcement_events WHERE ts > ? AND result = 'block'", (cutoff,)
    ).fetchone()[0]
    bypasses = conn.execute(
        "SELECT COUNT(*) FROM enforcement_events WHERE ts > ? AND result = 'bypass'", (cutoff,)
    ).fetchone()[0]
    checks_total = conn.execute(
        "SELECT COUNT(*) FROM enforcement_events WHERE ts > ?", (cutoff,)
    ).fetchone()[0]

    # Top injected facts
    top_facts = conn.execute(
        """SELECT fact_key, COUNT(*) as cnt, AVG(score) as avg_score
           FROM injection_facts WHERE ts > ?
           GROUP BY fact_key ORDER BY cnt DESC LIMIT 10""",
        (cutoff,)
    ).fetchall()

    # Coaching triggers
    triggers = []
    if total > 0:
        skip_rate = (total - injected) / total
        if skip_rate > 0.5:
            triggers.append("short_prompt")
        if avg_terms and avg_terms < 2:
            triggers.append("no_terms_after_filter")
        if avg_tokens and avg_budget and avg_tokens / avg_budget < 0.3:
            triggers.append("budget_underutilized")
    if blocks > 0:
        triggers.append("hard_gate_fired")
    if bypasses > 0:
        triggers.append("enforcement_bypass")

    # Fetch matching coaching tips
    tips = []
    if triggers:
        placeholders = ",".join("?" * len(triggers))
        tips = [dict(r) for r in conn.execute(
            f"SELECT tip_key, title, body, category, severity FROM coaching_tips WHERE tip_key IN ({placeholders})",
            triggers
        ).fetchall()]

    return {
        "period_hours": hours,
        "prompts": {
            "total": total,
            "injected": injected,
            "skip_breakdown": {r[0]: r[1] for r in skipped},
            "avg_terms_filtered": round(avg_terms or 0, 1),
            "avg_entries_injected": round(avg_entries or 0, 1),
            "avg_tokens_used": int(avg_tokens or 0),
            "avg_budget": int(avg_budget or 0),
            "utilization_pct": round((avg_tokens or 0) / (avg_budget or 1) * 100, 1),
        },
        "enforcement": {
            "total_checks": checks_total,
            "blocks": blocks,
            "bypasses": bypasses,
        },
        "top_facts": [{"key": r[0], "count": r[1], "avg_score": round(r[2], 2)} for r in top_facts],
        "coaching": tips,
    }


def get_violations(limit: int = 50) -> list[dict]:
    """Get recent enforcement events for review."""
    try:
        ingest_enforcement_spool()
    except Exception:
        pass
    conn = _get_conn()
    rows = conn.execute(
        "SELECT * FROM enforcement_events WHERE result IN ('block','bypass') ORDER BY ts DESC LIMIT ?",
        (limit,)
    ).fetchall()
    return [dict(r) for r in rows]


def _cli_session_start(argv: list) -> int:
    """`python3 -m gaius.telemetry session-start` — SessionStart hook entry.

    Reads the Claude/Grok envelope on stdin, hashes the local profile, upserts
    session_profiles. Always exits 0, prints nothing (fail-open hook contract).
    """
    import sys
    try:
        payload = json.load(sys.stdin)
        if not isinstance(payload, dict):
            return 0
        session_id = (payload.get("session_id") or payload.get("sessionId")
                      or os.environ.get("CLAUDE_SESSION_ID")
                      or os.environ.get("GROK_SESSION_ID") or "")
        cwd = payload.get("cwd") or payload.get("workspaceRoot") or os.getcwd()
        model = payload.get("model") or None
        from gaius.profile import profile_sha256
        digest = profile_sha256(cwd=cwd, model=model)
        log_session_profile(
            session_id, digest, cwd=str(cwd),
            harness=harness_of(payload) or "unknown",
            model=model or "",
            source="hook",
        )
    except Exception:
        pass
    return 0


def _cli_profile(argv: list) -> int:
    """profile-hash | profile-env | profile — operator / wrapper entry.

    profile-hash: prints the 64-char digest only.
    profile-env:  prints a merged OTEL_RESOURCE_ATTRIBUTES value (no export=).
    profile:      digest + inventory (names/counts, never file bodies).
    """
    import argparse
    import sys
    from gaius.profile import (
        build_profile, inventory_lines, merge_otel_resource, profile_sha256,
    )

    mode = argv[0] if argv else "profile"
    rest = argv[1:] if argv else []
    p = argparse.ArgumentParser(prog=f"gaius.telemetry {mode}")
    p.add_argument("--cwd", default=os.getcwd())
    p.add_argument("--model", default=None)
    try:
        ns, _ = p.parse_known_args(rest)
    except SystemExit:
        return 0
    try:
        pinned = os.environ.get("KUB0_PROFILE_SHA256") or ""
        from gaius.profile import is_digest
        if is_digest(pinned):
            digest = pinned.strip()
        else:
            digest = profile_sha256(cwd=ns.cwd, model=ns.model)
    except Exception:
        return 0
    if mode == "profile-hash":
        sys.stdout.write(digest + "\n")
        return 0
    if mode == "profile-env":
        merged = merge_otel_resource(
            os.environ.get("OTEL_RESOURCE_ATTRIBUTES", ""), digest)
        sys.stdout.write(merged + "\n")
        return 0
    try:
        doc = build_profile(cwd=ns.cwd, model=ns.model)
        sys.stdout.write(inventory_lines(doc, digest))
    except Exception:
        sys.stdout.write(f"kub0.profile.sha256={digest}\n")
    return 0


if __name__ == "__main__":
    import sys
    _args = sys.argv[1:]
    if _args and _args[0] == "tool-event":
        sys.exit(_cli_tool_event(_args[1:]))
    if _args and _args[0] == "ingest-enforcement":
        print(f"ingested {ingest_enforcement_spool()} enforcement event(s) from {_SPOOL_PATH}")
        sys.exit(0)
    if _args and _args[0] == "session-start":
        sys.exit(_cli_session_start(_args[1:]))
    if _args and _args[0] in ("profile", "profile-hash", "profile-env"):
        sys.exit(_cli_profile(_args))
    sys.exit(0)
