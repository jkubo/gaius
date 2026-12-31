"""Whose row is it? Every name in telemetry needs a proof; without one the field stays empty."""
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

from gaius import degradation, harness_names, landscape, name_old_rows, telemetry
from gaius.hook_observer import harness_of

PKG_ROOT = Path(__file__).resolve().parents[1]
HOOKS = Path(__file__).resolve().parents[2] / "hooks"
CLAUDE = "0a1b2c3d-1111-4222-8333-444455556666"
OPEN = "ses_" + "0aB" * 8 + "xy"


def v7(at, tail):
    ms = f"{int(at * 1000):012x}"
    return f"{ms[:8]}-{ms[8:]}-7{tail:03x}-8000-00000000{tail:04x}"


NOW = time.time()
CODEX, GROK, LOST = v7(NOW - 3600, 1), v7(NOW - 7200, 2), v7(NOW - 9000, 3)
PATHS = {"claude": f"/h/.claude/projects/-x/{CLAUDE}.jsonl", "codex": f"/h/.codex/sessions/2026/12/29/rollout-2026-12-29T01-02-03-{CODEX}.jsonl"}


def codex_file(home, sid, at):
    day = time.strftime("%Y/%m/%d", time.localtime(at))
    path = home / ".codex/sessions" / day / f"rollout-{day.replace('/', '-')}T00-00-00-{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "GROK_HOME", "CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID",
                 "CODEX_THREAD_ID", "CODEX_SESSION_ID", "GROK_SESSION_ID", "GAIUS_HOOK_ACTIVE", "GAIUS_HOOK_HARNESS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".claude/projects/-x").mkdir(parents=True)
    (tmp_path / f".claude/projects/-x/{CLAUDE}.jsonl").touch()
    (tmp_path / ".grok/sessions/%2Fx" / GROK).mkdir(parents=True)
    codex_file(tmp_path, CODEX, NOW - 3600)
    return tmp_path


@pytest.fixture
def db(home, monkeypatch):
    path = home / "telemetry.db"
    monkeypatch.setattr(telemetry, "_DB_PATH", path)
    monkeypatch.setattr(degradation, "_DB_PATH", path)
    monkeypatch.setattr(telemetry, "_SPOOL_PATH", home / "spool.jsonl")
    monkeypatch.setattr(telemetry, "_conn", None)
    conn = telemetry._get_conn()
    degradation._init_schema(conn)
    yield conn
    conn.close()
    telemetry._conn = None


# ── the payload ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("payload,env,want", [
    ({"session_id": CLAUDE, "transcript_path": PATHS["claude"], "tool_name": "Bash"}, {}, "claude"),
    ({"session_id": CLAUDE, "tool_name": "Bash"}, {"CLAUDE_CODE_SESSION_ID": CLAUDE}, "claude"),
    ({"session_id": CODEX, "transcript_path": PATHS["codex"], "tool_name": "Bash"}, {}, "codex"),
    ({"session_id": CODEX, "turn_id": "1", "tool_name": "Bash"}, {}, "codex"),
    ({"session_id": CODEX}, {"CODEX_THREAD_ID": CODEX}, "codex"),
    ({"sessionId": GROK, "session_id": GROK, "toolName": "x", "tool_name": "x"}, {}, "grok"),
    ({"session_id": GROK}, {"GROK_SESSION_ID": GROK}, "grok"),
    # started from another harness's shell: its variables are there, but they name another session
    ({"session_id": CODEX, "transcript_path": PATHS["codex"]}, {"CLAUDE_CODE_SESSION_ID": CLAUDE, "CLAUDECODE": "1"}, "codex"),
    ({"session_id": CLAUDE, "transcript_path": PATHS["claude"]}, {"CODEX_THREAD_ID": CODEX, "GROK_SESSION_ID": GROK}, "claude"),
    # nothing that proves it: Claude's spelling is Codex's too
    ({"session_id": CODEX, "tool_name": "Bash"}, {"CLAUDE_CODE_SESSION_ID": CLAUDE}, ""),
    ({"session_id": CLAUDE, "transcript_path": f"/h/.claude/projects/-x/{CODEX}.jsonl"}, {}, ""),
    ({"session_id": CODEX, "turn_id": "1"}, {"GROK_SESSION_ID": CODEX}, ""),       # two claims
    ({"tool_name": "Bash"}, {"CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": ""}, ""),
    ({"session_id": 5, "transcript_path": 7}, {}, ""), ([], {}, ""), (None, {}, ""),
])
def test_payload(payload, env, want):
    assert harness_of(payload, env) == want


def send(monkeypatch, payload, event="pre"):
    monkeypatch.setattr(sys, "stdin", types.SimpleNamespace(read=lambda: json.dumps(payload)))
    assert telemetry._cli_tool_event([event]) == 0


def test_a_tool_row_says_who(db, monkeypatch):
    send(monkeypatch, {"session_id": CLAUDE, "transcript_path": PATHS["claude"], "tool_name": "Bash", "tool_input": {}})
    send(monkeypatch, {"session_id": CODEX, "transcript_path": PATHS["codex"], "tool_name": "Bash", "tool_input": {}}, "post")
    send(monkeypatch, {"sessionId": GROK, "toolName": "x", "toolInput": {}}, "fail")
    send(monkeypatch, {"session_id": CLAUDE, "tool_name": "Bash", "tool_input": {}})
    assert [r[0] for r in db.execute("SELECT harness FROM tool_events ORDER BY id")] == ["claude", "codex", "grok", None]


def test_only_the_four_names_are_stored(db):
    for name in ("unknown", "Claude", "mcp", ""):
        telemetry.log_tool_event("s", "t", harness=name)
        telemetry.log_prompt_event("s", "h", 1, 1, 1, harness=name)
        telemetry.log_enforcement_event("s", "h", "c", "allow", harness=name)
    for table in ("tool_events", "prompt_events", "enforcement_events"):
        assert {r[0] for r in db.execute(f"SELECT harness FROM {table}")} == {None}


# ── the guard's spool: a session id and nothing else ─────────────────────────

def spool(*sids):
    with open(telemetry._SPOOL_PATH, "a") as f:
        for sid in sids:
            f.write(json.dumps({"ts": NOW, "session_id": sid, "command_hash": "h", "check_name": "c", "result": "block"}) + "\n")


def names(db):
    return dict(db.execute("SELECT session_id, harness FROM enforcement_events"))


def test_spool_lines_are_named_by_their_session(db):
    want = {CLAUDE: "claude", CODEX: "codex", GROK: "grok", OPEN: "opencode", CLAUDE[:8]: "claude",
            CODEX[:8]: None, GROK[:8]: None, LOST: None, "": None, "me": None, "grok-tes": None, "../../x": None, "*": None, "ses_*": None}
    spool(*want)
    assert telemetry.ingest_enforcement_spool() == len(want)
    assert names(db) == want


def test_two_harnesses_with_one_id_name_nobody(home, db):
    (home / ".grok/sessions/%2Fx" / CLAUDE).mkdir()
    spool(CLAUDE, CODEX)
    telemetry.ingest_enforcement_spool()
    assert names(db) == {CLAUDE: None, CODEX: "codex"}


def test_eight_characters_name_only_claude(home, db):
    pruned = v7(NOW - 3600, 9)                          # a Grok session whose folder is gone, begun with CODEX
    assert pruned != CODEX and pruned[:8] == CODEX[:8]
    spool(pruned[:8], GROK[:8], CLAUDE[:8])
    telemetry.ingest_enforcement_spool()
    assert names(db) == {pruned[:8]: None, GROK[:8]: None, CLAUDE[:8]: "claude"}
    assert name_old_rows.judge("enforcement_events", pruned[:8], {}) == ("", "no proof")
    assert name_old_rows.judge("enforcement_events", CLAUDE[:8], {}) == ("claude", "file")


def test_an_agy_session_is_known_by_its_folder(home, db):
    agy, both = "939b8de0-4038-4b5a-9817-7064d3f0625f", CLAUDE
    for sid in (agy, both):
        (home / ".gemini/antigravity-cli/brain" / sid).mkdir(parents=True)
    spool(agy, agy[:8], both, CODEX)
    telemetry.ingest_enforcement_spool()
    assert names(db) == {agy: "agy", agy[:8]: "agy", both: None, CODEX: "codex"}


def test_a_session_without_a_file_is_known_from_its_calls(db, monkeypatch):
    send(monkeypatch, {"session_id": LOST, "transcript_path": f"/h/rollout-1-{LOST}.jsonl", "tool_name": "Bash"})
    spool(LOST)
    telemetry.ingest_enforcement_spool()
    assert names(db) == {LOST: "codex"}


def test_the_call_that_brings_the_lines_in_names_its_own_session(db, monkeypatch):
    monkeypatch.setattr(harness_names, "of_session", lambda *a: "")
    spool(LOST)
    send(monkeypatch, {"sessionId": LOST, "toolName": "x"})
    assert names(db) == {LOST: "grok"}


def test_a_call_without_an_id_names_nobody_elses_lines(db, monkeypatch):
    spool("unknown", CLAUDE)
    send(monkeypatch, {"turn_id": "1", "tool_name": "Bash"})
    assert names(db) == {"unknown": None, CLAUDE: "claude"}


def test_a_stop_while_naming_keeps_every_row(home, db):
    spool(CLAUDE, GROK, LOST)
    code = "import os\nfrom gaius import harness_names, telemetry\nharness_names.of_session = lambda *a: os._exit(9)\ntelemetry.ingest_enforcement_spool()"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env={
        "HOME": str(home), "PATH": os.environ["PATH"], "PYTHONPATH": str(PKG_ROOT),
        "GAIUS_CONFIG": os.devnull, "GAIUS_TELEMETRY_DB": str(home / "telemetry.db"),
        "GAIUS_ENFORCEMENT_SPOOL": str(telemetry._SPOOL_PATH)})
    assert out.returncode == 9, out.stderr
    assert telemetry._SPOOL_PATH.read_text() == ""
    assert names(db) == {CLAUDE: None, GROK: None, LOST: None}


def test_a_failure_while_naming_stores_every_row_once(db):
    db.execute("CREATE TRIGGER no BEFORE UPDATE ON enforcement_events BEGIN SELECT RAISE(ABORT, 'no'); END")
    spool(CLAUDE, GROK)
    assert telemetry.ingest_enforcement_spool() == 2
    assert telemetry._SPOOL_PATH.read_text() == "" and not db.in_transaction
    assert telemetry.ingest_enforcement_spool() == 0
    assert [tuple(r) for r in db.execute("SELECT session_id, harness FROM enforcement_events ORDER BY id")] == [(CLAUDE, None), (GROK, None)]


def test_only_the_lines_that_just_came_in_are_named(db):
    telemetry.log_enforcement_event(CLAUDE, "h", "c", "allow")      # an old row: name_old_rows' work, with its undo
    spool(CLAUDE, CLAUDE)
    telemetry.ingest_enforcement_spool()
    assert [r[0] for r in db.execute("SELECT harness FROM enforcement_events ORDER BY id")] == [None, "claude", "claude"]


def test_a_failed_lookup_costs_the_name_not_the_row(db, monkeypatch):
    def broken(*a):
        raise RuntimeError
    monkeypatch.setattr(harness_names, "of_session", broken)
    spool(CLAUDE, GROK)
    assert telemetry.ingest_enforcement_spool() == 2
    assert names(db) == {CLAUDE: None, GROK: None}


def test_codex_sessions_are_found_around_midnight_and_in_the_archive(home):
    before, archived = v7(NOW - 40 * 86400, 5), v7(NOW - 50 * 86400, 6)
    codex_file(home, before, NOW - 41 * 86400)          # the folder is the local day, the id is UTC
    (home / ".codex/archived_sessions").mkdir()
    (home / f".codex/archived_sessions/rollout-x-{archived}.jsonl").touch()
    assert [harness_names.of_session(s) for s in (before, archived)] == ["codex", "codex"]


# ── prompts and the MCP server ───────────────────────────────────────────────

def test_a_prompt_row_needs_proof(home, monkeypatch):
    def name(**env):
        for k in ("GAIUS_HOOK_HARNESS", "GAIUS_HOOK_DECLARED", "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID"):
            monkeypatch.delenv(k, raising=False)
        for k, v in {"GAIUS_HOOK_ACTIVE": "1", **env}.items():
            monkeypatch.setenv(k, v)
        return landscape._hook_harness()
    assert name(GAIUS_HOOK_HARNESS="codex", CLAUDE_SESSION_ID=LOST) == ""
    assert name(GAIUS_HOOK_HARNESS="codex", CLAUDE_SESSION_ID=LOST, CODEX_THREAD_ID=CODEX) == ""
    assert name(GAIUS_HOOK_HARNESS="codex", CLAUDE_SESSION_ID=CLAUDE, CODEX_THREAD_ID=CODEX) == "claude"
    assert name(GAIUS_HOOK_HARNESS="codex", CLAUDE_SESSION_ID=LOST, CODEX_THREAD_ID=LOST) == "codex"
    assert name(GAIUS_HOOK_HARNESS="codex", CLAUDE_SESSION_ID=CODEX) == "codex"
    assert name(GAIUS_HOOK_HARNESS="codex", CLAUDE_SESSION_ID=LOST, GAIUS_HOOK_DECLARED="codex") == "codex"
    assert name(GAIUS_HOOK_HARNESS="claude", CLAUDE_SESSION_ID=LOST, GAIUS_HOOK_DECLARED="codex") == ""
    assert name(GAIUS_HOOK_HARNESS="grok", CLAUDE_SESSION_ID=LOST) == "grok"
    assert name(GAIUS_HOOK_HARNESS="claude", CLAUDE_SESSION_ID=LOST, CLAUDE_CODE_SESSION_ID=LOST) == "claude"
    assert name(GAIUS_HOOK_HARNESS="claude", CLAUDE_SESSION_ID=CLAUDE) == "claude"
    assert name(GAIUS_HOOK_HARNESS="claude", CLAUDE_SESSION_ID=CODEX) == "codex"
    assert name(GAIUS_HOOK_HARNESS="claude", CLAUDE_SESSION_ID=LOST, CLAUDE_CODE_SESSION_ID=CLAUDE) == ""
    assert name(GAIUS_HOOK_HARNESS="claude") == ""
    assert name(GAIUS_HOOK_HARNESS="claude", CLAUDE_SESSION_ID=CLAUDE, GAIUS_HOOK_ACTIVE="0") == ""


@pytest.mark.skipif(not (HOOKS / "gaius-hook-emit").exists(), reason="monorepo hooks only")
def test_the_prompt_hook_believes_the_payload_not_the_shell(home):
    def who(payload, **env):
        out = subprocess.run([sys.executable, str(HOOKS / "gaius-hook-emit"), "--read-input", "UserPromptSubmit"],
                             input=json.dumps(payload).encode(), capture_output=True, env={"HOME": str(home), "PATH": os.environ["PATH"], **env})
        return out.stdout.split(b"\0")[0].decode()
    claude = {"session_id": CLAUDE, "transcript_path": PATHS["claude"], "prompt": "x"}
    assert who(claude, CODEX_THREAD_ID=CODEX) == "claude"
    assert who({"session_id": CODEX, "transcript_path": PATHS["codex"], "prompt": "x"}) == "codex"
    assert who({"session_id": CODEX, "prompt": "x"}, GAIUS_HOOK_HARNESS="codex") == "codex"
    assert who({"session_id": LOST, "prompt": "x"}) == "claude"    # its rules for the output, not a name


@pytest.mark.skipif(not (HOOKS / "gaius-inject-prompt").exists(), reason="monorepo hooks only")
@pytest.mark.parametrize("hook,event", [("gaius-inject-prompt", "UserPromptSubmit"), ("gaius-inject-session-start", "SessionStart")])
def test_the_hooks_pass_on_that_they_were_started_with_codex(home, hook, event):
    text = (HOOKS / hook).read_text()
    cwd = re.search(r"^    (/\S+?/ansible)\|", text, re.M)       # session-start works in its own folders only
    (home / "bin").mkdir()
    (home / "bin/gaius").write_text('#!/bin/sh\n[ "$1" = inject ] && echo "$GAIUS_HOOK_HARNESS/$GAIUS_HOOK_DECLARED" >> "$HOME/seen"\nexit 0\n')
    (home / "bin/gaius").chmod(0o755)
    payload = {"session_id": LOST, "hook_event_name": event, "prompt": "a prompt that is long enough to count", "cwd": cwd[1] if cwd else str(home)}
    for args in (["--codex"], []):                      # the second time the shell still has the first one's variables
        subprocess.run(["bash", str(HOOKS / hook), *args], input=json.dumps(payload).encode(), capture_output=True, check=True, timeout=60, env={
            "HOME": str(home), "PATH": f"{home}/bin:/usr/bin:/bin", "TMPDIR": str(home), "GAIUS_TELEMETRY_DB": str(home / "t.db"),
            "CODEX_THREAD_ID": CODEX, "GAIUS_HOOK_DECLARED": "codex"})
    assert (home / "seen").read_text().split() == ["codex/codex", "codex/"]


def test_the_plugins_hook_passes_it_on_too(monkeypatch):
    from gaius import hook_context
    seen = []
    monkeypatch.setenv("GAIUS_HOOK_DECLARED", "codex")
    monkeypatch.setattr(hook_context, "_observer", {**hook_context._observer, "finish": lambda *a: None})
    monkeypatch.setattr(hook_context.subprocess, "run", lambda *a, **k: seen.append(k["env"]["GAIUS_HOOK_DECLARED"]) or types.SimpleNamespace(returncode=1))
    for codex in (True, False):
        hook_context._run(types.SimpleNamespace(plugin=False, codex=codex, event="UserPromptSubmit"), "x", "", "codex")
    assert seen == ["codex", ""]


def test_an_mcp_row_names_the_harness_that_started_the_server(db, monkeypatch):
    mcp_server = pytest.importorskip("gaius.mcp_server")
    from gaius import concord
    monkeypatch.setattr(concord, "_nearest_harness", lambda: ("grok", []))
    mcp_server._client.cache_clear()
    try:
        mcp_server.gaius_stats()
    except sqlite3.Error:
        pass                                            # no facts.db on this machine: the row comes first
    finally:
        mcp_server._client.cache_clear()
    assert db.execute("SELECT harness, source FROM tool_events").fetchall()[0][:] == ("grok", "mcp")


# ── rows of the transcript scan ──────────────────────────────────────────────

def fuel(db, sid, scanned, harness=None):
    db.execute("INSERT INTO turn_fuel (session_id, turn_index, ts, total, scanned_at, harness) VALUES (?, 1, ?, 5, ?, ?)",
               (sid, NOW, scanned, harness))
    db.execute("INSERT INTO degradation_events (session_id, event_type, turn_index, scanned_at, harness) VALUES (?, 'tool_error', 1, ?, ?)",
               (sid, scanned, harness))
    db.commit()


def test_scan_rows_are_named_by_file(home, db, capsys):
    old = "0a1b2c3d-1111-4222-8333-000000000000"        # it has a file too, but was scanned long ago
    (home / f".claude/projects/-x/{old}.jsonl").touch()
    fuel(db, CLAUDE, NOW)
    fuel(db, LOST, NOW)
    fuel(db, old, NOW - 9 * 86400)
    fuel(db, OPEN, NOW, "opencode")
    assert degradation.cmd_degradation(["names"]) == 0
    assert "turn_fuel 1, degradation_events 1" in capsys.readouterr().out
    for table in ("turn_fuel", "degradation_events"):
        assert dict(db.execute(f"SELECT session_id, harness FROM {table}")) == {CLAUDE: "claude", LOST: None, old: None, OPEN: "opencode"}


@pytest.mark.skipif(not (HOOKS / "gaius-nightly-sync").exists(), reason="monorepo hooks only")
@pytest.mark.parametrize("rc,says,errors", [(0, "harness names: turn_fuel 3", 0), (1, "FAILED (rc=1)", 1), (2, "skipped", 0), (124, "FAILED", 1)])
def test_the_nightly_names_them_and_goes_on(tmp_path, rc, says, errors):
    text = (HOOKS / "gaius-nightly-sync").read_text()
    block = text[text.index("# 5e. "):text.index("# 6. Upload")]
    (tmp_path / "gaius").write_text(f'#!/bin/sh\n[ "$*" = "degradation names" ] || exit 9\necho "harness names: turn_fuel 3"\nexit {rc}\n')
    (tmp_path / "gaius").chmod(0o755)
    out = subprocess.run(["bash", "-c", 'set -euo pipefail; LOG_PREFIX=[n]; ERRORS=()\n' + block + '\necho "errors ${#ERRORS[@]}"'],
                         env={"PATH": f"{tmp_path}:/usr/bin:/bin"}, capture_output=True, text=True)
    assert out.returncode == 0 and says in out.stdout and f"errors {errors}" in out.stdout, out.stdout + out.stderr


# ── the old rows ─────────────────────────────────────────────────────────────

FACTS, PROFILE, TWO = v7(NOW - 90 * 86400, 7), "11112222-3333-4444-8555-666677778888", v7(NOW - 95 * 86400, 10)


@pytest.fixture
def old(home, db):
    facts = sqlite3.connect(home / "facts.db")
    facts.execute("CREATE TABLE sessions (uuid TEXT, agent TEXT)")
    facts.executemany("INSERT INTO sessions VALUES (?, ?)", [(FACTS, "grok"), (f"rollout-x-{LOST}", "codex"), (GROK, "operator"), (TWO, "codex")])
    facts.commit()
    (home / ".grok/sessions/%2Fx" / TWO).mkdir()        # facts.db says Codex, the folder says Grok
    telemetry.log_session_profile(PROFILE, "d", harness="claude")
    telemetry.log_session_profile(v7(NOW - 100 * 86400, 8), "d", harness="claude")
    for sid in (CLAUDE, CODEX, GROK, OPEN, FACTS, LOST, PROFILE, TWO, v7(NOW - 100 * 86400, 8), "", "me"):
        telemetry.log_tool_event(sid, "t")
        telemetry.log_prompt_event(sid, "h", 1, 1, 1)
        telemetry.log_enforcement_event(sid, "h", "c", "allow")
    telemetry.log_enforcement_event(CLAUDE[:8], "h", "c", "allow")
    telemetry.log_tool_event("mcp", "t", source="mcp")
    fuel(db, LOST, NOW - 9 * 86400)                     # Codex's by facts.db, so not Claude's whoever wrote it
    fuel(db, "0a1b2c3d-1111-4222-8333-000000000000", NOW - 9 * 86400)
    return db


WANT = {CLAUDE: "claude", CODEX: "codex", GROK: "grok", OPEN: "opencode", FACTS: "grok", LOST: "codex",
        PROFILE: "claude", TWO: None, v7(NOW - 100 * 86400, 8): None, "": None, "me": None}


def dump(db):
    return {t: [tuple(r) for r in db.execute(f"SELECT * FROM {t} ORDER BY rowid")] for t in name_old_rows.KEYS}


def test_old_rows_show_changes_nothing(home, old, capsys):
    before = dump(old)
    assert name_old_rows.main(["--store", str(home)]) == 0
    out = capsys.readouterr().out
    assert dump(old) == before and "nothing was changed" in out
    assert "2  claude (by file)" in out                 # the full id and the short one
    assert "tool_events 1: me 1" in out and "or typed by hand" in out
    assert not list(home.glob("telemetry.db.*names*"))


def test_old_rows_apply_and_undo(home, old, capsys):
    before = dump(old)
    assert name_old_rows.main(["--store", str(home), "--yes"]) == 0
    for table in ("prompt_events", "enforcement_events"):
        got = dict(old.execute(f"SELECT session_id, harness FROM {table}"))
        assert {k: got[k] for k in WANT} == WANT
    assert dict(old.execute("SELECT session_id, harness FROM tool_events")) == {**WANT, "mcp": None}
    assert names(old)[CLAUDE[:8]] == "claude"
    assert [r[0] for r in old.execute("SELECT harness FROM turn_fuel ORDER BY rowid")] == [None, "claude"]
    copy, undo = next(home.glob("*.before-names-*")), next(home.glob("*.names-undo-*"))
    assert all(p.stat().st_mode & 0o077 == 0 for p in (copy, undo))
    assert dump(sqlite3.connect(copy)) == before
    telemetry.log_tool_event(CLAUDE, "later", harness="claude")     # a row named by its own payload stays
    after = dump(old)
    assert name_old_rows.main(["--undo", str(undo)]) == 0 and dump(old) == after
    assert name_old_rows.main(["--undo", str(undo), "--yes"]) == 0
    now = dump(old)
    assert now["tool_events"].pop()[-2:] == ("claude", None) and now == before


def test_the_commands_it_shows_are_for_the_python_that_has_gaius(home, old, capsys):
    python = shlex.quote(sys.executable)
    with pytest.raises(SystemExit):
        name_old_rows.main(["--help"])
    help_text = capsys.readouterr().out
    assert help_text.count(f"{python} -m gaius.name_old_rows") == 3 and "PYTHON" not in help_text
    before = dump(old)
    assert name_old_rows.main(["--store", str(home), "--yes"]) == 0
    line = re.search(r"^undo: (.+)$", capsys.readouterr().out, re.M)[1]
    assert line.startswith(python + " ") and dump(old) != before
    subprocess.run(shlex.split(line), check=True, capture_output=True, env={**os.environ, "PYTHONPATH": str(PKG_ROOT)})
    assert dump(old) == before


def test_undo_leaves_a_name_that_somebody_changed_since(home, old):
    assert name_old_rows.main(["--store", str(home), "--yes"]) == 0
    old.execute("UPDATE prompt_events SET harness = 'grok' WHERE session_id = ?", (CLAUDE,))
    old.commit()
    assert name_old_rows.main(["--undo", str(next(home.glob("*.names-undo-*"))), "--yes"]) == 0
    assert {k: v for k, v in old.execute("SELECT session_id, harness FROM prompt_events") if v} == {CLAUDE: "grok"}


def test_old_rows_need_room_for_the_copy(home, old, monkeypatch):
    before = dump(old)
    monkeypatch.setattr(name_old_rows.os, "statvfs", lambda p: types.SimpleNamespace(f_bavail=1, f_frsize=1))
    with pytest.raises(SystemExit, match="nothing changed"):
        name_old_rows.main(["--store", str(home), "--yes"])
    assert dump(old) == before


def test_old_rows_in_steps(home, old, monkeypatch):
    monkeypatch.setattr(name_old_rows, "STEP", 3)
    before = dump(old)
    assert name_old_rows.main(["--store", str(home), "--yes"]) == 0
    assert dict(old.execute("SELECT session_id, harness FROM prompt_events")) == WANT
    assert name_old_rows.main(["--undo", str(next(home.glob("*.names-undo-*"))), "--yes"]) == 0
    assert dump(old) == before


def test_mcp_fact_add_session_id_includes_opencode_and_agy(tmp_path, monkeypatch):
    import importlib
    from gaius import _core

    if "mcp" not in sys.modules:
        class _DummyServer:
            def __init__(self, *a, **kw):
                pass
            def tool(self, *a, **kw):
                return lambda fn: fn
        mcp_mod = types.ModuleType("mcp")
        mcp_mod.__path__ = []
        mcp_server_mod = types.ModuleType("mcp.server")
        mcp_server_mod.MCPServer = _DummyServer
        mcp_types_mod = types.ModuleType("mcp.types")
        mcp_types_mod.ToolAnnotations = lambda **kw: kw
        mcp_mod.server = mcp_server_mod
        mcp_mod.types = mcp_types_mod
        monkeypatch.setitem(sys.modules, "mcp", mcp_mod)
        monkeypatch.setitem(sys.modules, "mcp.server", mcp_server_mod)
        monkeypatch.setitem(sys.modules, "mcp.types", mcp_types_mod)
        monkeypatch.delitem(sys.modules, "gaius.mcp_server", raising=False)

    srv = importlib.import_module("gaius.mcp_server")
    monkeypatch.setattr(srv, "log_tool_event", lambda **kw: None, raising=False)
    monkeypatch.setattr(telemetry, "log_tool_event", lambda **kw: None)
    db_path = tmp_path / "facts.db"
    monkeypatch.setattr(_core, "DB_PATH", db_path)
    seen = []
    orig_upsert = _core.upsert_fact

    def _capture(*args, **kwargs):
        seen.append(kwargs.get("session_uuid"))
        return orig_upsert(*args, **kwargs)

    monkeypatch.setattr(_core, "upsert_fact", _capture)
    env_keys = (
        "GAIUS_SESSION_UUID", "CLAUDE_SESSION_ID", "GROK_SESSION_ID",
        "CODEX_SESSION_ID", "CODEX_THREAD_ID", "OPENCODE_SESSION_ID",
        "ANTIGRAVITY_ROOT_CONVERSATION_ID", "ANTIGRAVITY_CONVERSATION_ID",
    )
    for k in env_keys:
        monkeypatch.delenv(k, raising=False)

    # OpenCode id
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_opencode_test_1")
    srv.gaius_fact_add("The widget timeout is 30 seconds in staging.", "ops")
    assert seen[-1] == "ses_opencode_test_1"

    # Existing id keeps precedence over OpenCode
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thread-1")
    srv.gaius_fact_add("The widget timeout is 45 seconds in staging.", "ops")
    assert seen[-1] == "codex-thread-1"
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.delenv("OPENCODE_SESSION_ID")

    # agy conversation id
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "agy-conv-1")
    srv.gaius_fact_add("The widget timeout is 60 seconds in staging.", "ops")
    assert seen[-1] == "agy-conv-1"

    # agy root conversation id wins over child conversation id
    monkeypatch.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", "agy-root-1")
    srv.gaius_fact_add("The widget timeout is 90 seconds in staging.", "ops")
    assert seen[-1] == "agy-root-1"
