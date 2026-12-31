"""Facts from agy (Google Antigravity CLI) and `gaius agy-retire`.

Run:
    pytest tests/test_agy_facts.py -v
"""
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

import pytest

os.environ["GAIUS_CONFIG"] = "/dev/null"
sys.path.insert(0, str(Path(__file__).parent.parent))

import gaius._core as _core  # noqa: E402
from gaius import parsers, retire  # noqa: E402
from gaius.parsers import (  # noqa: E402
    AgyIndexError, RetireSettingsError, _discover_agy_sessions, parse_agy_events,
)
from tests.test_opencode_facts import configure, rollout  # noqa: E402

ANSWER = "The queue retries five times and then parks the message in the dead letter table."
OTHER = "Backups run every night at two and are kept for thirty days on the second disk."
THIRD = "The certificate is renewed ten days before it ends, by the job on the first node."
T0_MS = 1_790_000_000_000  # 2026-09-21T14:13:20+00:00


def _iso(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).isoformat()


def agy_settings(agy=(), opencode=(), grok=(), models=()):
    return {
        "retire": {
            "exclude_dirs": {
                "agy": [str(d) for d in agy],
                "opencode": [str(d) for d in opencode],
                "grok": [str(d) for d in grok],
            },
            "exclude_models": list(models),
        }
    }


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(_core, "STAGING_DIR", tmp_path / "staged")
    monkeypatch.setattr(_core, "_gaius_cfg", agy_settings())
    monkeypatch.setattr(_core, "_gaius_cfg_error", "")
    monkeypatch.delenv("GAIUS_AGY_DIR", raising=False)


class AgyStore:
    """Made-up ~/.gemini/antigravity-cli store matching the documented schema."""

    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        (self.root / "brain").mkdir(exist_ok=True)
        self.db_path = self.root / "conversation_summaries.db"
        self.db = sqlite3.connect(self.db_path, isolation_level=None)
        self.db.execute(
            """CREATE TABLE conversation_summaries (
                conversation_id TEXT,
                title TEXT NOT NULL DEFAULT "",
                step_count INTEGER,
                last_modified_time DATETIME NOT NULL,
                workspace_uris TEXT NOT NULL,
                parent_conversation_id TEXT NOT NULL DEFAULT "",
                project_id TEXT
            )"""
        )
        self.step = {}

    def transcript_path(self, sid: str) -> Path:
        p = self.root / "brain" / sid / ".system_generated" / "logs" / "transcript_full.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        return p

    def index(self, sid: str, folders=("/work/app",), parent: str = "", raw_uris=None):
        if raw_uris is None:
            uris = json.dumps(["file://" + quote(str(f), safe="/") for f in folders])
        else:
            uris = raw_uris
        self.db.execute(
            "INSERT INTO conversation_summaries VALUES (?, '', 0, '2026-09-21T14:13:20Z', ?, ?, '')",
            (sid, uris, parent),
        )

    def session(self, sid: str, folders=("/work/app",), parent: str = "", raw_uris=None):
        self.index(sid, folders=folders, parent=parent, raw_uris=raw_uris)
        self.transcript_path(sid).touch()

    def write_raw(self, sid: str, line: str):
        with open(self.transcript_path(sid), "a") as f:
            f.write(line + "\n")

    def append(self, sid: str, record: dict):
        n = self.step.get(sid, 0)
        self.step[sid] = n + 1
        self.write_raw(sid, json.dumps({"step_index": n, **record}))

    def history(self, sid: str, display: str, ts_ms: int = T0_MS):
        with open(self.root / "history.jsonl", "a") as f:
            f.write(json.dumps({"conversationId": sid, "display": display, "timestamp": ts_ms}) + "\n")

    def ask(self, sid: str, text: str, ts_ms: int = T0_MS, typed: bool = True,
            history_ms: int | None = None, wrap: bool = True, extra: str = ""):
        body = (f"<USER_REQUEST>\n{text}\n</USER_REQUEST>\n"
                f"<ADDITIONAL_METADATA>\nCurrent time: {_iso(ts_ms)}\n</ADDITIONAL_METADATA>{extra}"
                if wrap else text)
        self.append(sid, {
            "source": "USER_EXPLICIT",
            "type": "USER_INPUT",
            "status": "DONE",
            "created_at": _iso(ts_ms),
            "content": body,
        })
        if typed:
            self.history(sid, text, ts_ms if history_ms is None else history_ms)

    def answer(self, sid: str, content: str | None = ANSWER, model="gemini-4-neon-high",
               status: str = "DONE", tool_calls=None, ts_ms: int = T0_MS + 1000):
        rec = {
            "source": "MODEL",
            "type": "PLANNER_RESPONSE",
            "status": status,
            "created_at": _iso(ts_ms),
        }
        if model is not None:
            rec["model"] = model
        if content is not None:
            rec["content"] = content
        if tool_calls is not None:
            rec["tool_calls"] = tool_calls
        self.append(sid, rec)


@pytest.fixture
def agy(tmp_path):
    store = AgyStore(tmp_path / "antigravity-cli")
    yield store
    store.db.close()


def parse(agy: AgyStore, sid: str = "s1"):
    discovered = {p.name: p for p in _discover_agy_sessions(agy.root)}
    return parse_agy_events(discovered[sid])


def run(agy: AgyStore):
    conn = _core.init_db(_core.DB_PATH)
    retire._retire_event_sessions(
        agy.root, parse_agy_events, "agy-facts", "agy", conn,
        discover_fn=_discover_agy_sessions, reread=True,
    )
    return conn


def facts(conn):
    return [r[0] for r in conn.execute("SELECT fact_text FROM facts ORDER BY id")]


# ── Point 1: settings first ──────────────────────────────────────────────────

def test_missing_or_broken_settings_hold_back_agy_while_other_harnesses_go_on(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(_core, "PROJECT_DIR", tmp_path / "none")
    monkeypatch.setattr(_core, "EXTRA_SESSIONS_DIR", None)
    monkeypatch.setattr(retire, "OPENCODE_DB", tmp_path / "no-opencode.db")

    store = AgyStore(home / ".gemini/antigravity-cli")
    store.session("a1")
    store.ask("a1", "How often does the queue retry?")
    store.answer("a1", ANSWER)
    chat = home / ".grok/sessions/%2Fwork/g1/chat_history.jsonl"
    chat.parent.mkdir(parents=True)
    chat.write_text(json.dumps({"type": "assistant", "content": OTHER}) + "\n")
    rollout(home / ".codex/sessions", THIRD)

    def go():
        code = 0
        try:
            retire.cmd_retire([])
        except SystemExit as e:
            code = e.code
        sources = {r[0] for r in _core.init_db(_core.DB_PATH).execute("SELECT source FROM facts")}
        return code, sources

    # Missing retire.exclude_dirs.agy: Grok and Codex still run, agy waits and run exits 1
    configure(tmp_path, monkeypatch, "retire:\n  exclude_dirs:\n    grok: []\n")
    assert go() == (1, {"grok", "codex"})
    err = capsys.readouterr().err
    assert "retire.exclude_dirs.agy is missing" in err
    with pytest.raises(RetireSettingsError):
        list(_discover_agy_sessions(store.root))

    # Manual `gaius agy-retire` exits 1 before opening facts.db
    monkeypatch.setattr(retire, "init_db", lambda: pytest.fail("facts.db was opened"))
    with pytest.raises(SystemExit) as end:
        retire.cmd_agy_retire(["--dir", str(store.root)])
    assert end.value.code == 1
    monkeypatch.setattr(retire, "init_db", _core.init_db)

    # Bad folder in agy: stops both Grok and agy, Codex still runs
    _core.DB_PATH.unlink()
    configure(tmp_path, monkeypatch, "retire:\n  exclude_dirs:\n    agy: [/no/such/folder]\n    grok: []\n")
    assert go() == (1, {"codex"})
    assert "does not exist" in capsys.readouterr().err

    # Clear settings let agy through too
    configure(tmp_path, monkeypatch, "retire:\n  exclude_dirs:\n    agy: []\n    grok: []\n")
    assert go() == (0, {"grok", "codex", "agy"})
    assert "Error" not in capsys.readouterr().err
    store.db.close()


def test_without_agy_installed_nothing_changes_for_anybody(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(_core, "PROJECT_DIR", tmp_path / "none")
    monkeypatch.setattr(_core, "EXTRA_SESSIONS_DIR", None)
    monkeypatch.setattr(retire, "OPENCODE_DB", tmp_path / "no-opencode.db")
    rollout(home / ".codex/sessions", THIRD)
    configure(tmp_path, monkeypatch, None)
    retire.cmd_retire([])  # no SystemExit
    conn = _core.init_db(_core.DB_PATH)
    assert [r[0] for r in conn.execute("SELECT source FROM facts")] == ["codex"]


# ── Point 2: left out ────────────────────────────────────────────────────────

def test_excluded_folders_links_multi_unreadable_empty_and_subagents_are_left_out(agy, tmp_path, monkeypatch):
    lab = tmp_path / "my lab"
    lab.mkdir()
    link = tmp_path / "link"
    link.symlink_to(lab)
    monkeypatch.setattr(_core, "_gaius_cfg", agy_settings(agy=[lab]))

    agy.session("itself", folders=[lab])
    agy.session("below", folders=[lab / "sub"])
    agy.session("link", folders=[link])
    agy.session("link-sub", folders=[link / "deep"])
    agy.session("multi", folders=["/work/app", lab])
    agy.session("child", folders=["/work/app"], parent="below")
    agy.session("grandchild", folders=["/work/app"], parent="child")
    agy.session("empty", folders=[])
    agy.session("empty-child", folders=["/work/app"], parent="empty")
    agy.session("not-json", raw_uris="{broken")
    agy.session("not-list", raw_uris='{"a": "file:///work/app"}')
    agy.session("no-scheme", raw_uris='["/work/app"]')
    agy.session("http-uri", raw_uris='["http://example.com/work"]')
    agy.session("with-host", raw_uris='["file://somehost/work/app"]')
    agy.session("bad-ipv6", raw_uris='["file://[x"]')
    agy.session("nul-byte", raw_uris='["file:///work/a%00b"]')
    agy.session("half-utf8", raw_uris='["file:///work/%c3"]')
    agy.session("bad-pct", raw_uris='["file:///work/%2"]')
    agy.session("multi-bad", raw_uris='["file:///work/app", "file://host/other"]')
    # Allowed sessions:
    agy.session("ok", folders=["/work/app"])
    agy.session("spaced", folders=["/work/my app"])
    agy.session("near", folders=[f"{lab}oratory"])
    agy.session("prefixed", folders=[f"/work{lab}"])

    assert {p.name for p in _discover_agy_sessions(agy.root)} == {"ok", "spaced", "near", "prefixed"}


def test_left_out_once_stays_out_and_each_run_says_how_many(agy, tmp_path, monkeypatch, capsys):
    lab = tmp_path / "lab"
    lab.mkdir()
    monkeypatch.setattr(_core, "_gaius_cfg", agy_settings(agy=[lab]))

    agy.session("s1", folders=[lab])
    agy.answer("s1", ANSWER)
    agy.session("s2", folders=[])
    agy.answer("s2", THIRD)
    agy.session("s3", folders=["/work/app"])
    agy.answer("s3", OTHER)

    # Dry run remembers and stores nothing, and reports both counts with their own words
    retire.cmd_agy_retire(["--dir", str(agy.root), "--dry-run"])
    out = capsys.readouterr().out
    assert "s3: 1 events" in out
    assert "Left out by folder: 1 agy sessions" in out
    assert "Left out (folder or parent not known): 1 agy sessions" in out
    conn = _core.init_db(_core.DB_PATH)
    for table in ("facts", "sessions", "left_out_sessions"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0

    # Real run records ONLY s1 (certain excluded folder) in left_out_sessions; s2 is this-run only
    conn = run(agy)
    assert facts(conn) == [OTHER]
    out = capsys.readouterr().out
    assert "Left out by folder: 1 agy sessions" in out and "left_out_sessions" in out
    assert "Left out (folder or parent not known): 1 agy sessions" in out
    assert {r[0] for r in conn.execute("SELECT uuid FROM left_out_sessions WHERE agent = 'agy'")} == {"s1"}

    # Both move to an allowed folder and s1 spawns a child: s1 and its child stay out, s2 is now read
    agy.db.execute("""UPDATE conversation_summaries SET workspace_uris = '["file:///work/app"]'""")
    agy.session("later", folders=["/work/app"], parent="s1")
    agy.answer("later", "A child of a left-out session must never contribute a fact to the store.")
    conn = run(agy)
    assert facts(conn) == [OTHER, THIRD]
    assert {r[0] for r in conn.execute("SELECT uuid FROM left_out_sessions WHERE agent = 'agy'")} == {
        "s1", "later"
    }
    out = capsys.readouterr().out
    assert "Left out by folder: 2 agy sessions" in out
    assert "folder or parent not known" not in out

    # Deleting from left_out_sessions is the way back in
    conn.execute("DELETE FROM left_out_sessions")
    conn.commit()
    assert len(facts(run(agy))) == 4


def test_empty_unreadable_and_missing_parent_are_temporary_not_permanent(agy, tmp_path, monkeypatch, capsys):
    lab = tmp_path / "lab"
    lab.mkdir()
    monkeypatch.setattr(_core, "_gaius_cfg", agy_settings(agy=[lab]))

    agy.session("s_empty", folders=[])
    agy.answer("s_empty", ANSWER)
    agy.session("s_empty_child", folders=["/work/app"], parent="s_empty")
    agy.answer("s_empty_child", OTHER)
    agy.session("s_bad", raw_uris="{broken")
    agy.answer("s_bad", THIRD)
    # Sub-agent with its own allowed folder, whose parent is not yet in the index, and its child
    agy.session("s_orphan", folders=["/work/app"], parent="missing_parent")
    agy.ask("s_orphan", "Orphan prompt", ts_ms=T0_MS, typed=True)
    agy.answer("s_orphan", "The standby worker drains queued events before switching over to primary.")
    agy.session("s_orphan_child", folders=["/work/app"], parent="s_orphan")
    agy.answer("s_orphan_child", "The cache warms lazily on the first lookup after a cold restart of the node.")
    # Sub-agent whose missing parent will later appear in an excluded folder
    agy.session("s_orphan_excl", folders=["/work/app"], parent="later_excluded")
    agy.answer("s_orphan_excl", "This fact must never appear once its parent turns out to be excluded.")

    conn = run(agy)
    assert facts(conn) == []
    assert conn.execute("SELECT count(*) FROM left_out_sessions").fetchone()[0] == 0
    out = capsys.readouterr().out
    assert "Left out (folder or parent not known): 6 agy sessions" in out
    assert "Left out by folder:" not in out

    # Now agy fills in s_empty's folder and both missing parents
    agy.db.execute(
        """UPDATE conversation_summaries SET workspace_uris = '["file:///work/app"]' WHERE conversation_id = 's_empty'"""
    )
    agy.index("missing_parent", folders=["/work/app"])
    agy.index("later_excluded", folders=[lab])

    conn = run(agy)
    assert len(facts(conn)) == 4
    # Orphan's prompt must still never become a subject (it is a sub-agent)
    staged_orphan = json.loads((_core.STAGING_DIR / "agy-facts/s_orphan.jsonl").read_text().strip())
    assert staged_orphan["subject"] == "(no preceding user query)"
    # Only the excluded parent and its child are permanently stored in left_out_sessions
    assert {r[0] for r in conn.execute("SELECT uuid FROM left_out_sessions WHERE agent = 'agy'")} == {
        "later_excluded", "s_orphan_excl",
    }
    out = capsys.readouterr().out
    assert "Left out by folder: 2 agy sessions" in out
    assert "Left out (folder or parent not known): 1 agy sessions" in out


# ── Point 3: index errors, unknown sessions, read-only & WAL ─────────────────

@pytest.mark.parametrize("how", ["missing", "not-db", "missing-col", "bad-utf8", "corrupt-page", "locked"])
def test_unreadable_index_reads_zero_agy_sessions_and_ends_with_error(tmp_path, monkeypatch, capsys, how):
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(_core, "PROJECT_DIR", tmp_path / "none")
    monkeypatch.setattr(_core, "EXTRA_SESSIONS_DIR", None)
    monkeypatch.setattr(retire, "OPENCODE_DB", tmp_path / "no-opencode.db")
    rollout(home / ".codex/sessions", OTHER)

    store = AgyStore(home / ".gemini/antigravity-cli")
    store.session("s1")
    store.answer("s1", ANSWER)

    locker = None
    try:
        if how == "missing":
            store.db.close()
            store.db_path.unlink()
        elif how == "not-db":
            store.db.close()
            store.db_path.write_text("definitely not a sqlite database file at all")
        elif how == "missing-col":
            store.db.execute("DROP TABLE conversation_summaries")
            store.db.execute("CREATE TABLE conversation_summaries (conversation_id TEXT)")
        elif how == "bad-utf8":
            # Row 1 is clean so LIMIT 1 would succeed; row 2 has invalid UTF-8 TEXT
            store.db.execute(
                "INSERT INTO conversation_summaries VALUES ('s2', '', 0, '2026-09-21T14:13:20Z', "
                "CAST(X'5b2266696c653a2f2f2f776f726b2f626164ff225d' AS TEXT), '', '')"
            )
        elif how == "corrupt-page":
            # Fill multiple pages so page 2 (row 1) is intact while a later page is corrupted
            for i in range(80):
                store.db.execute(
                    "INSERT INTO conversation_summaries VALUES (?, ?, 0, '2026-09-21T14:13:20Z', ?, '', '')",
                    (f"pad-{i:03d}", "x" * 600, '["file:///work/app"]'),
                )
            store.db.close()
            raw = bytearray(store.db_path.read_bytes())
            # Corrupt the last 4KB page; SELECT ... LIMIT 1 still works, full scan fails
            raw[-200:] = b"\xff" * 200
            store.db_path.write_bytes(bytes(raw))
            with sqlite3.connect(store.db_path) as probe:
                assert probe.execute("SELECT conversation_id FROM conversation_summaries LIMIT 1").fetchone() is not None
        elif how == "locked":
            store.db.close()
            locker = sqlite3.connect(store.db_path, isolation_level=None)
            locker.execute("BEGIN EXCLUSIVE")
            real = parsers._agy_db
            monkeypatch.setattr(parsers, "_agy_db", lambda p, timeout=30: real(p, timeout=0.05))

        with pytest.raises(AgyIndexError):
            list(_discover_agy_sessions(store.root))

        # Manual agy-retire exits 1
        with pytest.raises(SystemExit) as end:
            retire.cmd_agy_retire(["--dir", str(store.root)])
        assert end.value.code == 1
        assert "Error:" in capsys.readouterr().err

        # Full `gaius retire` still imports Codex, reads 0 agy sessions, and exits 1
        with pytest.raises(SystemExit) as end:
            retire.cmd_retire([])
        assert end.value.code == 1
        conn = _core.init_db(_core.DB_PATH)
        assert {r[0] for r in conn.execute("SELECT source FROM facts")} == {"codex"}
    finally:
        if locker is not None:
            locker.execute("ROLLBACK")
            locker.close()
        try:
            store.db.close()
        except sqlite3.Error:
            pass


def test_session_unknown_to_index_is_left_for_a_later_run(agy):
    # Transcript on disk before conversation_summaries row exists (0.9s window)
    agy.answer("late", ANSWER)
    conn = run(agy)
    assert facts(conn) == []
    assert conn.execute("SELECT count(*) FROM left_out_sessions").fetchone()[0] == 0

    # Once agy writes the index row, the next run reads it
    agy.index("late", folders=["/work/app"])
    assert facts(run(agy)) == [ANSWER]


def test_index_opened_read_only_and_wal_writer_safe(agy):
    agy.session("s1")
    agy.answer("s1", ANSWER)
    with parsers._agy_db(agy.db_path) as db, pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.execute("DELETE FROM conversation_summaries")
    agy.db.execute("PRAGMA journal_mode = WAL")
    # Simulate agy actively writing a new row in WAL mode while gaius reads
    agy.db.execute("BEGIN IMMEDIATE")
    try:
        agy.session("s2")
        agy.answer("s2", OTHER)
        assert [p.name for p in _discover_agy_sessions(agy.root)] == ["s1"]
    finally:
        agy.db.execute("COMMIT")
    assert {p.name for p in _discover_agy_sessions(agy.root)} == {"s1", "s2"}


# ── Point 4: subject from typed prompt only, never sub-agent ─────────────────

def test_typed_prompt_is_subject_with_wrapper_stripped_and_queued_timing(agy):
    agy.session("s1")
    # Prompt typed 500ms after created_at (within 1s) with <USER_SETTINGS_CHANGE> trailing block
    agy.ask("s1", "How often does the queue retry?", ts_ms=T0_MS, typed=True,
            history_ms=T0_MS + 500, extra="\n<USER_SETTINGS_CHANGE>\nmodel changed\n</USER_SETTINGS_CHANGE>")
    agy.answer("s1", ANSWER, ts_ms=T0_MS + 2000)
    # Prompt typed 10s earlier while waiting in queue
    agy.ask("s1", "When do backups run?", ts_ms=T0_MS + 20_000, typed=True, history_ms=T0_MS + 10_000)
    agy.answer("s1", OTHER, ts_ms=T0_MS + 22_000)

    ev1, ev2 = parse(agy, "s1")
    assert ev1["subject"] == "How often does the queue retry?"
    assert ev1["said_at"] == ev1["timestamp"] == _iso(T0_MS)
    assert ev2["subject"] == "When do backups run?"
    assert ev2["said_at"] == ev2["timestamp"] == _iso(T0_MS + 20_000)


def test_untyped_programmatic_future_and_subagent_prompts_are_never_subject(agy):
    agy.session("s1")
    # Programmatic prompt (source USER_EXPLICIT, not in history.jsonl)
    agy.ask("s1", "Automated trigger from script", ts_ms=T0_MS, typed=False)
    agy.answer("s1", ANSWER, ts_ms=T0_MS + 1000)

    # Typed once, then re-injected programmatically with identical text
    agy.ask("s1", "Check backup schedule", ts_ms=T0_MS + 5000, typed=True)
    agy.answer("s1", OTHER, ts_ms=T0_MS + 6000)
    agy.ask("s1", "Check backup schedule", ts_ms=T0_MS + 9000, typed=False)
    agy.answer("s1", THIRD, ts_ms=T0_MS + 10_000)

    # History timestamp more than 1s AFTER prompt created_at -> does not match
    agy.ask("s1", "Future entry", ts_ms=T0_MS + 20_000, typed=True, history_ms=T0_MS + 25_000)
    fourth = "The worker pool drains inflight jobs for thirty seconds before exiting cleanly."
    agy.answer("s1", fourth, ts_ms=T0_MS + 21_000)

    # History entry for another conversation does not match s1
    agy.history("other-conv", "Other session prompt", ts_ms=T0_MS + 30_000)
    agy.ask("s1", "Other session prompt", ts_ms=T0_MS + 30_000, typed=False)
    fifth = "Replication checkpoints flush every minute and verify the checksum on disk."
    agy.answer("s1", fifth, ts_ms=T0_MS + 31_000)

    evs = parse(agy, "s1")
    assert [e["subject"] for e in evs] == [
        "(no preceding user query)",
        "Check backup schedule",
        "(no preceding user query)",
        "(no preceding user query)",
        "(no preceding user query)",
    ]

    # Sub-agent: even if a matching history row existed, prompt is NEVER the subject
    agy.session("child", parent="s1")
    agy.ask("child", "Sub-agent task prompt", ts_ms=T0_MS, typed=True)
    agy.answer("child", ANSWER, ts_ms=T0_MS + 1000)
    assert parse(agy, "child")[0]["subject"] == "(no preceding user query)"


def test_parent_comes_from_index_once_and_direct_parse_has_no_subject(agy, monkeypatch):
    agy.session("s1")
    agy.ask("s1", "First top-level question", ts_ms=T0_MS, typed=True)
    agy.answer("s1", ANSWER, ts_ms=T0_MS + 1000)
    agy.session("s2")
    agy.ask("s2", "Second top-level question", ts_ms=T0_MS, typed=True)
    agy.answer("s2", OTHER, ts_ms=T0_MS + 1000)
    agy.session("child", parent="s1")
    agy.ask("child", "Sub-agent prompt", ts_ms=T0_MS, typed=True)
    agy.answer("child", THIRD, ts_ms=T0_MS + 1000)

    opens = 0
    real_db = parsers._agy_db

    def counting_db(path, timeout=30):
        nonlocal opens
        opens += 1
        return real_db(path, timeout=timeout)

    monkeypatch.setattr(parsers, "_agy_db", counting_db)
    run(agy)
    # Exactly one index open across all three sessions (no per-session re-open)
    assert opens == 1
    assert json.loads((_core.STAGING_DIR / "agy-facts/s1.jsonl").read_text().strip())["subject"] == "First top-level question"
    assert json.loads((_core.STAGING_DIR / "agy-facts/child.jsonl").read_text().strip())["subject"] == "(no preceding user query)"

    # Calling parse_agy_events(plain_path) directly opens no DB and keeps subject empty (safe)
    opens = 0
    [ev] = parse_agy_events(agy.root / "brain" / "s1")
    assert opens == 0
    assert ev["subject"] == "(no preceding user query)"


def test_fact_key_depends_on_session_and_answer_not_subject(agy):
    long_answer = ANSWER + " " + ("detail " * 400)
    agy.session("s1")
    agy.ask("s1", "How often does the queue retry?", ts_ms=T0_MS, typed=True)
    agy.answer("s1", long_answer, ts_ms=T0_MS + 1000)
    agy.session("s2")
    agy.ask("s2", "Different session prompt", ts_ms=T0_MS, typed=True)
    agy.answer("s2", long_answer, ts_ms=T0_MS + 1000)

    ev1_with_history = parse(agy, "s1")[0]
    ev2 = parse(agy, "s2")[0]
    assert ev1_with_history["subject"] == "How often does the queue retry?"
    assert ev1_with_history["fact_key"] != ev2["fact_key"]  # same answer in two sessions -> two keys

    conn = run(agy)
    assert conn.execute("SELECT count(*) FROM facts").fetchone()[0] == 2

    # agy trims history.jsonl -> subject changes, key MUST stay identical, no duplicate stored
    (agy.root / "history.jsonl").unlink()
    ev1_without_history = parse(agy, "s1")[0]
    assert ev1_without_history["subject"] == "(no preceding user query)"
    assert ev1_without_history["fact_key"] == ev1_with_history["fact_key"]
    assert run(agy).execute("SELECT count(*) FROM facts").fetchone()[0] == 2

    # Reviewer deletes/tombstones s1's fact, then history arrives later -> must NOT come back
    conn.execute("UPDATE facts SET tombstoned_at = 'now', tombstone_reason = 'wrong' WHERE fact_key = ?",
                 (ev1_with_history["fact_key"],))
    conn.commit()
    agy.history("s1", "How often does the queue retry?", ts_ms=T0_MS)
    conn = run(agy)
    assert conn.execute(
        "SELECT count(*) FROM facts WHERE fact_key = ? AND tombstoned_at IS NULL",
        (ev1_with_history["fact_key"],),
    ).fetchone()[0] == 0


def test_deeply_nested_json_is_unreadable_not_a_crash(agy, capsys):
    deep = "[" * 200_000 + "]" * 200_000
    agy.session("s_deep_uri", raw_uris=deep)
    agy.answer("s_deep_uri", THIRD)

    agy.session("s_ok")
    with open(agy.root / "history.jsonl", "a") as f:
        f.write(deep + "\n")
    agy.write_raw("s_ok", deep)
    agy.ask("s_ok", "How often does the queue retry?", ts_ms=T0_MS, typed=True)
    agy.answer("s_ok", ANSWER, ts_ms=T0_MS + 1000)

    conn = run(agy)
    assert facts(conn) == [ANSWER]
    assert json.loads((_core.STAGING_DIR / "agy-facts/s_ok.jsonl").read_text().strip())[
        "subject"
    ] == "How often does the queue retry?"
    assert conn.execute("SELECT count(*) FROM left_out_sessions").fetchone()[0] == 0
    assert "Left out (folder or parent not known): 1 agy sessions" in capsys.readouterr().out


# ── Point 5: credentials, short answers, noise, non-answers ──────────────────

@pytest.mark.parametrize("kw", [
    dict(tool_calls=[{"name": "run_command", "args": {"CommandLine": "ls"}}]),
    dict(status="ERROR"),
    dict(status="RUNNING"),
    dict(content=None),
])
def test_tool_calls_unfinished_and_empty_responses_give_no_facts(agy, kw):
    agy.session("s1")
    agy.ask("s1", "Check the queue", typed=True)
    agy.answer("s1", **{**dict(content=ANSWER), **kw})
    assert parse(agy) == []


@pytest.mark.parametrize("text", [
    "The answer is five.",
    "Here it is, as asked: FORGEJO_TOKEN=abcdef and some more text",
    "Here it is, as asked: ghp_" + "a1B2" * 9 + " and some more text",
    "Let me check the queue settings first and then look at the logs.",
])
def test_short_secret_and_boilerplate_answers_give_no_fact(agy, text):
    agy.session("s1")
    agy.ask("s1", "How often does the queue retry?", typed=True)
    agy.answer("s1", text)
    assert parse(agy) == []


def test_long_answer_cut_secret_checked_to_end_and_prompt_secret_dropped(agy):
    agy.session("s1")
    agy.ask("s1", "use ghp_" + "a1B2" * 9 + " to query", typed=True)
    agy.answer("s1", "Done. " + ANSWER)  # short boilerplate opener -> dropped
    agy.answer("s1", ANSWER + " x" * 2000 + " password: " + "x7Kp2Qw9" + "Zr4")  # secret past 2000 -> dropped
    agy.answer("s1", ANSWER + " x" * 2000)  # clean long answer -> kept & cut to 2000
    [ev] = parse(agy)
    assert ev["subject"] == "(no preceding user query)"
    assert len(ev["description"]) == 2000


# ── Point 6: model, family, missing model, exclude_models ────────────────────

@pytest.mark.parametrize("model, want_family, want_version", [
    ("gemini-4-neon-high", "gemini", "gemini-4-neon-high"),
    ("claude-sonnet-4-5", "claude", "claude-sonnet-4-5"),
    ("gpt-5.4", "codex", "gpt-5.4"),
    ("qwen/qwen3-coder", "qwen", "qwen/qwen3-coder"),
    ("7b", "agy", "7b"),
    (None, "gemini", "unknown"),
    ("", "gemini", "unknown"),
])
def test_model_and_family_and_september_missing_model(agy, model, want_family, want_version):
    agy.session("s1")
    agy.answer("s1", ANSWER, model=model)
    [ev] = parse(agy)
    assert (ev["model_family"], ev["model_version"]) == (want_family, want_version)


def test_exclude_models_holds_back_agy_answers_and_recovers_when_emptied(agy, monkeypatch, capsys):
    agy.session("mixed")
    agy.answer("mixed", ANSWER, model="gemini-helium-high")
    agy.answer("mixed", OTHER, model="gemini-4-neon-high")
    agy.session("only")
    agy.answer("only", THIRD, model="gemini-helium-high")

    monkeypatch.setattr(_core, "_gaius_cfg", agy_settings(models=["gemini-helium-high", "wrong-name"]))
    for _ in range(2):
        conn = run(agy)
        assert facts(conn) == [OTHER]
        assert "Left out by model: gemini-helium-high 2, wrong-name 0" in capsys.readouterr().out
    assert [r[0] for r in conn.execute("SELECT uuid FROM sessions")] == ["mixed"]

    monkeypatch.setattr(_core, "_gaius_cfg", agy_settings(models=[]))
    assert facts(run(agy)) == [OTHER, ANSWER, THIRD]
    assert "Left out" not in capsys.readouterr().out


# ── Point 7: idempotency, grown session, broken lines & unknown records ──────

def test_reread_idempotent_grown_session_adds_only_new_and_broken_lines_survive(agy):
    agy.session("s1")
    agy.write_raw("s1", "{broken json line")
    agy.write_raw("s1", json.dumps(["not", "a", "dict"]))
    agy.append("s1", {"type": "UNKNOWN_FUTURE_STEP", "status": "DONE", "content": "ignored"})
    agy.append("s1", {"type": "USER_INPUT", "content": 123, "created_at": _iso(T0_MS)})
    agy.append("s1", {"type": "PLANNER_RESPONSE", "status": "DONE", "content": 999})
    agy.append("s1", {"type": "PLANNER_RESPONSE", "status": "DONE", "content": ANSWER, "model": {"bad": 1}})
    agy.ask("s1", "How often does the queue retry?", ts_ms=T0_MS + 1000, typed=True)
    agy.answer("s1", ANSWER, ts_ms=T0_MS + 2000)

    conn = run(agy)
    assert facts(conn) == [ANSWER]

    def state(c):
        return [tuple(r) for t in ("facts", "sessions") for r in c.execute(f"SELECT * FROM {t}")]

    before = state(conn)
    staged = (_core.STAGING_DIR / "agy-facts/s1.jsonl").read_bytes()
    assert state(run(agy)) == before
    assert (_core.STAGING_DIR / "agy-facts/s1.jsonl").read_bytes() == staged

    # Tombstone the first fact, grow the session with a second answer
    conn.execute("UPDATE facts SET tombstoned_at = 'now', tombstone_reason = 'wrong'")
    conn.commit()
    agy.ask("s1", "When do backups run?", ts_ms=T0_MS + 5000, typed=True)
    agy.answer("s1", OTHER, ts_ms=T0_MS + 6000)
    conn = run(agy)
    assert [r[0] for r in conn.execute("SELECT fact_text FROM facts WHERE tombstoned_at IS NULL")] == [OTHER]
    assert len((_core.STAGING_DIR / "agy-facts/s1.jsonl").read_text().splitlines()) == 2


# ── Point 8: agy is its own agent in the store ───────────────────────────────

def test_agy_is_its_own_agent_in_store_and_does_not_mutate_other_harnesses(agy, monkeypatch):
    assert _core.FORMAT_BY_AGENT["agy"] == "agy"
    assert _core.PRINCIPAL_BY_AGENT["agy"] == "agy"
    assert _core.agent_to_principal("agy") == "agy"
    assert "agy" in _core.SUPPORTED_FORMATS
    assert _core.COMMANDS["agy-retire"] is retire.cmd_agy_retire

    monkeypatch.setattr(retire, "tag_domains_from_specs", lambda text, specs: ["general"])
    yes = "The storage controller restarts the volume server after a missed health check on node three."
    no = "The storage controller restarts the volume server after a missed health check on node three: broken."

    conn = _core.init_db(_core.DB_PATH)
    _core.upsert_fact(conn, domain="general", fact_key="claude1", fact_text=yes,
                      agent="claude", session_uuid="0" * 8 + "claude",
                      provenance="inference", source="claude")
    old_id = conn.execute("SELECT max(id) FROM facts").fetchone()[0]
    before = [tuple(r) for r in conn.execute("SELECT * FROM facts WHERE id = ?", (old_id,))]

    agy.session("s1")
    agy.answer("s1", no)
    retire.cmd_retire(["--format", "agy", "--dir", str(agy.root)])

    conn = _core.init_db(_core.DB_PATH)
    assert [tuple(r) for r in conn.execute("SELECT * FROM facts WHERE id = ?", (old_id,))] == before
    row = conn.execute(
        "SELECT source, source_agent, agents, conflict_with, review_state FROM facts WHERE source = 'agy'"
    ).fetchone()
    assert tuple(row) == ("agy", "agy", '["agy"]', str(old_id), "pending")
    assert [tuple(r) for r in conn.execute("SELECT uuid, agent FROM sessions")] == [("s1", "agy")]


# ── Point 10: no text of a session in any message or error ───────────────────

def test_no_session_text_in_any_message_or_error(agy, capsys):
    canary = "CANARY_PRIVATE_SESSION_TEXT_991"
    agy.session("s1")
    agy.write_raw("s1", "{broken " + canary)
    agy.append("s1", {"type": "USER_INPUT", "content": [canary], "created_at": canary})
    agy.append("s1", {"type": "USER_INPUT", "content": f"<USER_REQUEST>\n{canary}\n</USER_REQUEST>",
                      "created_at": canary})
    agy.append("s1", {"type": "PLANNER_RESPONSE", "status": "DONE", "content": [canary]})
    agy.append("s1", {"type": "PLANNER_RESPONSE", "status": "DONE", "content": canary + " " * 40,
                      "model": [canary]})
    agy.append("s1", {"type": "PLANNER_RESPONSE", "status": "DONE",
                      "content": f"{canary} ghp_" + "a1B2" * 9 + " trailing text here"})
    with open(agy.root / "history.jsonl", "a") as f:
        f.write("{broken " + canary + "\n")
    agy.session("s2", raw_uris=f'["file://[{canary}"]')

    run(agy)
    captured = capsys.readouterr()
    assert canary not in captured.out and canary not in captured.err

    # Also test non-UTF-8 TEXT column in conversation_summaries.db (sqlite3 puts raw text in OperationalError!)
    bad_hex = (canary.encode("utf-8") + b"\xff").hex()
    agy.db.execute(
        f"INSERT INTO conversation_summaries VALUES ('s3', '', 0, '2026-09-21T14:13:20Z', "
        f"CAST(X'{bad_hex}' AS TEXT), '', '')"
    )
    with pytest.raises(AgyIndexError) as exc_info:
        list(_discover_agy_sessions(agy.root))
    assert canary not in str(exc_info.value)

    with pytest.raises(SystemExit):
        retire.cmd_agy_retire(["--dir", str(agy.root)])
    captured = capsys.readouterr()
    assert canary not in captured.out and canary not in captured.err
