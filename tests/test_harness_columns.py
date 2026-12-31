"""Rows from other harnesses share telemetry.db with Claude's, and Claude's numbers stay Claude's.

`codex()` below writes what gaius_praetorium.harness_rows writes: tool calls and the commands
inside them with source='store', and fuel rows with a harness.
"""
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path

import pytest

from gaius import actions, degradation, mi7
from gaius import telemetry as t

HOOKS = Path(__file__).resolve().parents[2] / "hooks"
NOW = time.time()


@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "telemetry.db"
    monkeypatch.setattr(t, "_DB_PATH", path)
    monkeypatch.setattr(t, "_conn", None)
    monkeypatch.setattr(degradation, "_DB_PATH", path)
    conn = degradation._get_conn()
    t._get_conn()
    yield conn
    conn.close()
    t._conn.close()
    monkeypatch.setattr(t, "_conn", None)


def claude(conn):
    for i, working in enumerate((0, 90_000, 200_000), 1):
        degradation.store(conn, "claude-1", [dict(
            turn_index=i, ts=NOW, working=working, total=working + 10, floor=10,
            cache_read=working, cache_creation=5)],
            [dict(session_id="claude-1", ts=NOW, event_type="tool_error", tool="Bash", target="x",
                  detail="", turn_index=i, working=working, total=working + 10, floor=10)])
    t.log_tool_event("claude-1", "Bash", {"command": "git status"}, event="pre", call_id="a")
    t.log_tool_event("claude-1", "Bash", {"command": "git status"}, event="post", call_id="a")


def codex(conn):
    for call, event, level, args in (
            ("b", "pre", 1, '{"cmd":"git log"}'), ("b", "fail", 1, None),
            ("cmd:c", "fail", 2, '{"command":"git log"}'), ("cmd:d", "pre", 2, '{"command":"ls"}')):
        conn.execute(
            "INSERT INTO tool_events (ts, session_id, tool_name, args_sha256, args_redacted, source,"
            " event, call_id, harness, level) VALUES (?, 'codex-1', 'exec_command', ?, ?, 'store',"
            " ?, ?, 'codex', ?)", (NOW - 500, call, args, event, call, level))
    # `working` is empty when a harness records only sums. The report cannot put that in a band.
    for i, working in enumerate((None, 150_000), 1):
        conn.execute(
            "INSERT INTO turn_fuel (session_id, turn_index, ts, working, total, cache_read, harness)"
            " VALUES ('codex-1', ?, ?, ?, 260000, 7, 'codex')", (i, NOW + 900, working))
    conn.execute(
        "INSERT INTO degradation_events (session_id, ts, event_type, working, turn_index, target,"
        " harness) VALUES ('codex-1', 1, 'tool_error', 150000, 1, '', 'codex'),"
        " ('codex-1', 1, 'compact_boundary', 150000, 1, '', 'codex')")
    conn.commit()


def test_claude_numbers_do_not_move_when_codex_rows_arrive(db):
    claude(db)
    before = degradation.report(db), degradation.cache_stats(db, 1), degradation.cache_stats(db, 1, 7)
    codex(db)
    assert before == (degradation.report(db), degradation.cache_stats(db, 1),
                      degradation.cache_stats(db, 1, 7))
    assert before[0]["n_turns"] == 3 and before[0]["n_events"] == 3


def test_an_older_claude_scan_leaves_the_harness_empty_and_still_counts(db):
    claude(db)
    want = degradation.report(db)
    assert {r[0] for r in db.execute("SELECT harness FROM turn_fuel")} == {"claude"}
    db.execute("UPDATE turn_fuel SET harness = NULL")
    db.execute("UPDATE degradation_events SET harness = NULL")
    assert degradation.report(db) == want


def test_actions_count_the_harness_call_and_not_the_command_inside(db):
    claude(db)
    codex(db)
    calls = actions.load(actions.open_ro(t._DB_PATH), 0)
    assert [(c["call_id"], c["state"]) for c in calls] == [("b", "failed"), ("a", "returned")]
    # A failure in an old session file is not when the hook began to record failures.
    assert actions._coverage(db, calls)["failures_recorded_since"] is None


def test_actions_read_a_database_older_than_the_columns(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE tool_events (id INTEGER PRIMARY KEY, ts, session_id, event, tool_name,"
                 " args_redacted, call_id)")
    conn.execute("INSERT INTO tool_events VALUES (1, 5, 's', 'pre', 'Read', '{}', 'x')")
    calls = actions.load(conn, 0)
    assert len(calls) == 1 and actions._coverage(conn, calls)["unknown"] == 1


def test_mi7_sample_holds_only_calls_a_hook_saw(db):
    claude(db)
    codex(db)
    items, metrics = mi7.extract(t._DB_PATH, 0, NOW + 1000, cap=10)
    assert metrics["pre_rows"] == 1 and "git status" in items[0]["model_input"]


def _insert(conn, call, event, source="store", harness="codex", session="s"):
    return conn.execute(
        "INSERT INTO tool_events (ts, session_id, event, call_id, source, harness, level)"
        " VALUES (1, ?, ?, ?, ?, ?, 1) ON CONFLICT DO NOTHING",
        (session, event, call, source, harness)).rowcount


def test_the_store_holds_one_call_and_one_result_per_call(db):
    t.init_store_index(db)
    t.init_store_index(db)
    assert [_insert(db, "x", e) for e in ("pre", "pre", "fail", "post", "fail")] == [1, 0, 1, 0, 0]
    assert _insert(db, "x", "post", session="other") == 1
    assert _insert(db, "x", "post", harness="grok") == 1
    # Hooks write as before, twice if they like, also with no harness.
    assert [_insert(db, "x", "post", source="hook", harness=h) for h in (None, None, "codex")] == [1, 1, 1]


def test_an_old_writer_works_on_the_new_schema(db):
    """The INSERTs of the release before this one, column lists as they shipped."""
    db.execute("INSERT INTO tool_events (ts, session_id, tool_name, args_sha256, args_redacted, source,"
               " event, project, state_sha256, result_sha256, call_id, exit_code, error_kind)"
               " VALUES (1,'s','Bash','h','{}','hook','pre','',NULL,NULL,'c',NULL,NULL)")
    db.execute("INSERT INTO enforcement_events (ts, session_id, command_hash, check_name, result, skill,"
               " message) VALUES (1,'s','h','c','block','','')")
    db.execute("INSERT INTO prompt_events (ts, session_id, prompt_hash) VALUES (1,'s','h')")
    db.execute("INSERT INTO turn_fuel (session_id, turn_index, ts, working, total, floor, cache_read,"
               " cache_creation, scanned_at) VALUES ('s',1,1,0,5,5,1,1,1) ON CONFLICT(session_id,"
               " turn_index) DO UPDATE SET total=excluded.total")
    for table in ("tool_events", "enforcement_events", "prompt_events", "turn_fuel"):
        assert db.execute(f"SELECT harness FROM {table}").fetchall()[0][0] is None


def test_log_functions_record_the_harness_they_are_given(db):
    t.log_tool_event("s", "exec", {}, harness="codex", level=1)
    t.log_prompt_event("s", "h", 1, 1, 1, harness="grok")
    t.log_enforcement_event("s", "h", "rule", "block", harness="opencode")
    t.log_enforcement_event("s", "h", "rule", "block")
    assert tuple(db.execute("SELECT harness, level FROM tool_events").fetchone()) == ("codex", 1)
    assert db.execute("SELECT harness FROM prompt_events").fetchone()[0] == "grok"
    assert [r[0] for r in db.execute("SELECT harness FROM enforcement_events")] == ["opencode", None]


def test_a_missing_harness_column_costs_the_label_and_not_the_row(db, monkeypatch):
    monkeypatch.setattr(t, "_HARNESS_COLS_OK", set())
    t.log_prompt_event("s", "h", 1, 1, 1, harness="grok")
    t.log_enforcement_event("s", "h", "rule", "block", harness="grok")
    assert db.execute("SELECT harness FROM prompt_events").fetchall()[0][0] is None
    assert db.execute("SELECT count(*) FROM enforcement_events").fetchone()[0] == 1


def test_columns_are_added_to_an_older_database(tmp_path):
    conn = sqlite3.connect(tmp_path / "old.db")
    conn.execute("CREATE TABLE prompt_events (id INTEGER PRIMARY KEY, ts REAL, session_id, prompt_hash,"
                 " skip_reason)")
    conn.execute("CREATE TABLE enforcement_events (id INTEGER PRIMARY KEY, ts REAL)")
    conn.execute("CREATE TABLE tool_events (id INTEGER PRIMARY KEY, ts REAL, session_id, event, source)")
    conn.execute("CREATE TABLE turn_fuel (session_id, turn_index, ts, working, total, floor, scanned_at)")
    conn.execute("CREATE TABLE degradation_events (session_id, event_type)")
    t._init_schema(conn)
    degradation._init_schema(conn)
    for table in ("prompt_events", "enforcement_events", "tool_events", "turn_fuel", "degradation_events"):
        assert "harness" in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}, table
    assert t._HARNESS_COLS_OK == {"prompt_events", "enforcement_events"}


@pytest.mark.skipif(not (HOOKS / "gaius-nightly-sync").exists(), reason="monorepo hooks only")
@pytest.mark.parametrize("columns, want", [
    ("ts REAL, harness TEXT", "9"),     # the newest Claude row, not the fresh Codex one
    ("ts REAL", "0"),                   # an older database: every row is Claude's
])
def test_nightly_measures_the_age_of_the_claude_scan(tmp_path, columns, want):
    text = (HOOKS / "gaius-nightly-sync").read_text()
    block = re.search(r'^ *FUEL_CLAUDE=.*?\|\| FUEL_RC=\$\?$', text, re.S | re.M).group(0)
    (tmp_path / ".gaius").mkdir()
    conn = sqlite3.connect(tmp_path / ".gaius/telemetry.db")
    conn.execute(f"CREATE TABLE turn_fuel ({columns})")
    now = time.time()
    for ts, harness in ((now - 9.5 * 3600, None), (now - 20 * 3600, "claude"), (now - 60, "codex")):
        conn.execute("INSERT INTO turn_fuel VALUES (?, ?)" if "harness" in columns
                     else "INSERT INTO turn_fuel VALUES (?)", (ts, harness)[:columns.count(",") + 1])
    conn.commit()
    done = subprocess.run(["bash", "-euo", "pipefail", "-c", f"FUEL_RC=0\n{block}\necho $FUEL_AGE_H,$FUEL_RC"],
                          env={**os.environ, "HOME": str(tmp_path)}, capture_output=True, text=True)
    assert done.stdout.strip() == f"{want},0", done.stderr


def test_a_hook_result_and_one_from_the_file_make_one_answer(db):
    """A failure wins over a plain return, an exit code over none, in any order."""
    for n, (rows, want) in enumerate((
            ([("post", None, "hook"), ("fail", 2, "store")], ("failed", 2)),
            ([("fail", 2, "store"), ("post", None, "hook")], ("failed", 2)),
            ([("post", None, "hook"), ("post", 0, "store")], ("returned", 0)),
            ([("post", 2, "hook"), ("fail", None, "store")], ("failed", 2)),
            ([("post", 0, "hook"), ("fail", None, "store")], ("failed", None)),
            ([("fail", None, "hook"), ("post", 0, "store")], ("failed", 0)))):
        _insert(db, f"c{n}", "pre", source="hook")
        for event, code, source in rows:
            _insert(db, f"c{n}", event, source=source)
            db.execute("UPDATE tool_events SET exit_code = ? WHERE id = (SELECT max(id) FROM tool_events)", (code,))
        db.commit()
        (call,) = [c for c in actions.load(db, 0) if c["call_id"] == f"c{n}"]
        assert (call["state"], call["exit_code"]) == want, rows


@pytest.mark.skipif(not (HOOKS / "gaius-nightly-sync").exists(), reason="monorepo hooks only")
@pytest.mark.parametrize("rc, said, error", [
    (0, "codex: open marks: damaged 1\ntold up to: 17.5", None),
    (1, "codex: NEW since the last time: damaged 1\ntold up to: 17.5", "something new is left out"),
    (1, "Traceback (most recent call last):", "failed before it could answer"),
    (2, "invalid choice", None),            # an older gaius: said by the pillar, not here
    (3, "gaius harness: cannot open the store: file is not a database", "nobody looked"),
    (124, "", "exited 124"),
])
@pytest.mark.parametrize("delivered", [True, False])
def test_nightly_shows_every_open_mark_and_tells_a_new_one_once(tmp_path, rc, said, error, delivered):
    """What J was told is only written down once the alert reached him."""
    text = (HOOKS / "gaius-nightly-sync").read_text()
    look = re.search(r'^ *MARKS_FILE=.*?exited \$MARKS_RC"\)\n *fi$', text, re.S | re.M).group(0)
    tell = re.search(r'^if \[\[ \$\{#ERRORS\[@\]\} -gt 0 \]\]; then$.*?^fi$', text, re.S | re.M).group(0)
    stub = tmp_path / "gaius"
    stub.write_text(f'#!/bin/sh\necho "$*" >> "{tmp_path}/asked"\necho "{said}"\nexit {rc}\n')
    stub.chmod(0o755)
    (tmp_path / ".gaius").mkdir()

    def night():
        alert_body = "true" if delivered else 'ERRORS+=("not delivered")'
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", f'LOG_PREFIX="[2026-12-28 10:00:00]"; ERRORS=()\n'
             f'council_alert() {{ {alert_body}; }}\n'
             f'HEALTH=ok FACT_COUNT=1 EMBED_COUNT=1\n{look}\necho "ERRORS: ${{ERRORS[*]:-none}}"\n{tell}'],
            env={**os.environ, "HOME": str(tmp_path), "PATH": f"{tmp_path}:{os.environ['PATH']}"},
            capture_output=True, text=True)
    done = night()
    assert done.returncode == (1 if error else 0), done.stderr
    assert (said.splitlines() or [""])[0] in done.stdout or rc == 2
    assert (error or "ERRORS: none") in done.stdout
    night()
    kept = "17.5" if rc == 1 and "told" in said and delivered else "0"
    assert (tmp_path / "asked").read_text().splitlines() == [
        "harness marks --since 0", f"harness marks --since {kept}"]
    (tmp_path / ".gaius/harness-marks.told").write_text("nonsense\n")
    night()
    assert (tmp_path / "asked").read_text().splitlines()[-1] == "harness marks --since 0"
