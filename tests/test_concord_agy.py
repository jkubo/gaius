"""agy on the concord roster, session identity, lead/tree seats, and mail policy (Points 1-7, 11)."""
import argparse
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

from gaius import _core, concord as cc, concord_agy as ca, concord_lead as cl, concord_tree as ct

SAID = ["--quote", "you lead it", "--where", "test chat"]


def _make_db(agy_dir: Path, rows):
    db = agy_dir / "conversation_summaries.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE conversation_summaries ("
        "conversation_id TEXT, title TEXT, status TEXT, not_fully_idle INTEGER, "
        "has_waiting_steps INTEGER, parent_conversation_id TEXT, workspace_uris TEXT)"
    )
    conn.executemany(
        "INSERT INTO conversation_summaries VALUES (?,?,?,?,?,?,?)", rows
    )
    conn.commit()
    conn.close()
    return db


def _fake_proc(proc_root: Path, pid: int, comm: str, fds=(), start_ticks=None):
    pdir = proc_root / str(pid)
    (pdir / "fd").mkdir(parents=True, exist_ok=True)
    (pdir / "comm").write_text(comm + "\n")
    for idx, target in enumerate(fds, start=3):
        os.symlink(str(target), pdir / "fd" / str(idx))
    if start_ticks is not None:
        fields = ["0"] * 20
        fields[19] = str(start_ticks)
        (pdir / "stat").write_text(f"{pid} ({comm}) " + " ".join(fields) + "\n")
    return pdir


@pytest.fixture
def agy_env(tmp_path, monkeypatch):
    agy_dir = tmp_path / "agy"
    presence = agy_dir / "presence"
    presence.mkdir(parents=True)
    proc_root = tmp_path / "proc"
    proc_root.mkdir()
    monkeypatch.setenv("GAIUS_AGY_DIR", str(agy_dir))
    monkeypatch.setattr(ca, "PROC_ROOT", proc_root)
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(tmp_path / "no-grok"))
    monkeypatch.setenv("GAIUS_OPENCODE_DB", str(tmp_path / "no-opencode.db"))
    return argparse.Namespace(dir=agy_dir, presence=presence, proc=proc_root, tmp=tmp_path)


# ── Point 1: Roster rows, statuses, no title/prompt/folder ──────────────────────────

def test_roster_lists_held_locks_with_status_and_no_private_fields(agy_env):
    sids = {
        "busy": "1111aaaa-0000-4000-8000-000000000001",
        "idle": "2222bbbb-0000-4000-8000-000000000002",
        "wait": "3333cccc-0000-4000-8000-000000000003",
        "bg":   "4444dddd-0000-4000-8000-000000000004",
    }
    locks = {}
    for k, sid in sids.items():
        p = agy_env.presence / f"{sid}.lock"
        p.touch()
        locks[k] = p
    _fake_proc(agy_env.proc, 4101, "agy", [locks["busy"]])
    _fake_proc(agy_env.proc, 4102, "agy", [locks["idle"]])
    _fake_proc(agy_env.proc, 4103, "agy", [locks["wait"]])
    _fake_proc(agy_env.proc, 4104, "agy", [locks["bg"]])
    secret_title = "SECRET-TITLE-DO-NOT-LEAK"
    secret_uri = '["file:///secret/blind-eval-folder"]'
    _make_db(agy_env.dir, [
        (sids["busy"], secret_title, "CASCADE_RUN_STATUS_RUNNING", 0, 0, "", secret_uri),
        (sids["idle"], secret_title, "CASCADE_RUN_STATUS_IDLE", 0, 0, "", secret_uri),
        (sids["wait"], secret_title, "CASCADE_RUN_STATUS_RUNNING", 1, 1, "", secret_uri),
        (sids["bg"],   secret_title, "CASCADE_RUN_STATUS_IDLE", 1, 0, "", secret_uri),
    ])

    rows = cc._live_sessions()
    by_sid = {r["sessionId"]: r for r in rows}
    assert set(by_sid) == set(sids.values())
    assert by_sid[sids["busy"]]["status"] == "busy"
    assert by_sid[sids["idle"]]["status"] == "idle"
    assert by_sid[sids["wait"]]["status"] == "waiting"
    assert by_sid[sids["bg"]]["status"] == "busy"
    assert by_sid[sids["busy"]]["harness"] == "agy"
    assert by_sid[sids["busy"]]["name"] == "agy:1111aaaa"
    assert by_sid[sids["busy"]]["pid"] == 4101
    assert all(r["cwd"] == "" for r in rows)
    dump = json.dumps(rows)
    assert secret_title not in dump and "blind-eval-folder" not in dump


# ── Point 2: Filtering + DB resilience + one bad row/file ───────────────────────────

def test_roster_drops_subagents_unheld_other_users_and_survives_db_failures(agy_env, monkeypatch):
    good = "aaaa1111-0000-4000-8000-000000000001"
    bad_row = "bbbb2222-0000-4000-8000-000000000002"
    sub = "cccc3333-0000-4000-8000-000000000003"
    unheld = "dddd4444-0000-4000-8000-000000000004"
    other_user = "eeee5555-0000-4000-8000-000000000005"
    zombie = "ffff6666-0000-4000-8000-000000000006"
    for sid in (good, bad_row, sub, unheld, other_user, zombie):
        (agy_env.presence / f"{sid}.lock").touch()

    _fake_proc(agy_env.proc, 5001, "agy", ["/nonexistent/broken-target", agy_env.presence / f"{good}.lock"])
    _fake_proc(agy_env.proc, 5002, "agy", [agy_env.presence / f"{bad_row}.lock"])
    _fake_proc(agy_env.proc, 5003, "agy", [agy_env.presence / f"{sub}.lock"])
    _fake_proc(agy_env.proc, 5004, "agy", [agy_env.presence / f"{other_user}.lock"])
    _fake_proc(agy_env.proc, 5005, "agy", [])  # zombies have no open fds

    real_scandir = os.scandir

    class _OtherUidEntry:
        def __init__(self, entry):
            self._e = entry
            self.name = entry.name
            self.path = entry.path

        def stat(self):
            return argparse.Namespace(st_uid=os.getuid() + 1)

    def _scandir_with_other_uid(path):
        it = real_scandir(path)
        if Path(path) != agy_env.proc:
            return it
        with it:
            return [_OtherUidEntry(e) if e.name == "5004" else e for e in it]

    monkeypatch.setattr(os, "scandir", _scandir_with_other_uid)

    # Missing DB: held locks stay with status '?'
    no_db = {r["sessionId"]: r["status"] for r in ca.read_registry()}
    assert no_db == {good: "?", bad_row: "?", sub: "?"}

    # DB with subagent + one bad row + one good row
    db = _make_db(agy_env.dir, [
        (good, "", "CASCADE_RUN_STATUS_IDLE", 0, 0, "", '["file:///work"]'),
        (bad_row, "", "CASCADE_RUN_STATUS_IDLE", 0, "not-a-flag", "", '["file:///work"]'),
        (sub, "", "CASCADE_RUN_STATUS_RUNNING", 0, 0, good, '["file:///work"]'),
    ])
    got = {r["sessionId"]: r["status"] for r in ca.read_registry()}
    assert got == {good: "idle", bad_row: "?"}
    assert sub not in got and unheld not in got and other_user not in got and zombie not in got

    # Schema changed: rows stay with status '?'
    conn = sqlite3.connect(str(db))
    conn.execute("DROP TABLE conversation_summaries")
    conn.execute("CREATE TABLE other_table (x TEXT)")
    conn.commit()
    conn.close()
    changed = {r["sessionId"]: r["status"] for r in ca.read_registry()}
    assert changed == {good: "?", bad_row: "?", sub: "?"}

    # Locked DB: rows stay with status '?'
    _make_db(agy_env.dir, [(good, "", "CASCADE_RUN_STATUS_IDLE", 0, 0, "", '["file:///work"]')])
    blocker = sqlite3.connect(str(db), isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        ca_orig = ca._DB_TIMEOUT_SEC
        ca._DB_TIMEOUT_SEC = 0.05
        try:
            locked = {r["sessionId"]: r["status"] for r in ca.read_registry()}
            assert locked[good] == "?"
        finally:
            ca._DB_TIMEOUT_SEC = ca_orig
    finally:
        blocker.execute("ROLLBACK")
        blocker.close()


# ── Point 3: Cheap when absent & only inspects processes called `agy` ───────────────

def test_roster_is_cheap_when_no_agy_and_only_inspects_agy_procs(agy_env, monkeypatch):
    seen_dirs = []
    real_scandir = os.scandir

    def spy_scandir(path):
        seen_dirs.append(Path(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", spy_scandir)

    # No presence folder: one look at presence, zero /proc scans
    agy_env.presence.rmdir()
    assert ca.read_registry() == []
    assert seen_dirs == [agy_env.presence]

    # Presence exists with a lock, plus non-agy processes in fake /proc
    seen_dirs.clear()
    agy_env.presence.mkdir()
    lock = agy_env.presence / "12345678-0000-4000-8000-000000000000.lock"
    lock.touch()
    _fake_proc(agy_env.proc, 6001, "bash", [lock])
    _fake_proc(agy_env.proc, 6002, "claude", [lock])
    _fake_proc(agy_env.proc, 6003, "agy", [lock])

    rows = ca.read_registry()
    assert [r["pid"] for r in rows] == [6003]
    assert agy_env.proc / "6001" / "fd" not in seen_dirs
    assert agy_env.proc / "6002" / "fd" not in seen_dirs
    assert agy_env.proc / "6003" / "fd" in seen_dirs


# ── Point 4 & 5: _self_session identity, subagent climb, cross-harness & ambiguity ──

def test_self_session_uses_agy_env_climbs_subagent_and_never_borrows_parent(agy_env, monkeypatch):
    root = "aaaa1111-0000-4000-8000-000000000001"
    mid = "bbbb2222-0000-4000-8000-000000000002"
    leaf = "cccc3333-0000-4000-8000-000000000003"
    lock = agy_env.presence / f"{root}.lock"
    lock.touch()
    _fake_proc(agy_env.proc, 7001, "agy", [lock])
    _make_db(agy_env.dir, [
        (root, "", "CASCADE_RUN_STATUS_RUNNING", 0, 0, "", '["file:///work"]'),
        (mid, "", "CASCADE_RUN_STATUS_RUNNING", 0, 0, root, '["file:///work"]'),
        (leaf, "", "CASCADE_RUN_STATUS_RUNNING", 0, 0, mid, '["file:///work"]'),
    ])
    for k in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "GROK_SESSION_ID", "GROK_AGENT",
              "CODEX_SESSION_ID", "CODEX_THREAD_ID", "OPENCODE_SESSION_ID",
              "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID"):
        monkeypatch.delenv(k, raising=False)

    # Top-level agy inside sandbox (no visible parent)
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("", []))
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", root)
    assert cc._self_session() == (root, 7001, "agy:aaaa1111")
    assert cc._harness_of(root) == "agy"

    # Sub-agent climbs via DB parent_conversation_id even without ANTIGRAVITY_ROOT_CONVERSATION_ID
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", leaf)
    assert cc._self_session()[0] == root
    assert cc._harness_of(leaf) == "agy"

    # Unindexed sub-agent falls back to ANTIGRAVITY_ROOT_CONVERSATION_ID
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "unindexed-sub-9999")
    monkeypatch.setenv("ANTIGRAVITY_ROOT_CONVERSATION_ID", root)
    assert cc._self_session()[0] == root

    # Nearest harness is agy, env missing, leaked Claude env present -> anonymous, never Claude
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("agy", [7001]))
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.delenv("ANTIGRAVITY_ROOT_CONVERSATION_ID")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "claude-parent-id")
    sid = cc._self_session()[0]
    assert sid.startswith("shell-") and sid != "claude-parent-id"


@pytest.mark.parametrize("other_kind,env_key,other_sid", [
    ("claude", "CLAUDE_CODE_SESSION_ID", "claude-child-1"),
    ("codex", "CODEX_SESSION_ID", "codex-child-1"),
    ("grok", "GROK_SESSION_ID", "grok-child-1"),
    ("opencode", "OPENCODE_SESSION_ID", "opencode-child-1"),
])
def test_other_harness_from_agy_stays_itself_and_ambiguous_sandbox_is_anonymous(
        agy_env, monkeypatch, other_kind, env_key, other_sid):
    for k in ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "GROK_SESSION_ID", "GROK_AGENT",
              "CODEX_SESSION_ID", "CODEX_THREAD_ID", "OPENCODE_SESSION_ID",
              "ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "aaaa1111-0000-4000-8000-000000000001")
    monkeypatch.setenv(env_key, other_sid)
    if other_kind == "grok":
        monkeypatch.setenv("GROK_AGENT", "1")

    # Visible nearest harness = other harness -> stays itself
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: (other_kind, [8001]))
    assert cc._self_session()[0] == other_sid

    # No process above visible + both agy and other id set -> anonymous
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("", []))
    assert cc._self_session()[0].startswith("shell-")


# ── Point 6: concord_lead.caller & agy as lead, successor, worker ───────────────────

def test_concord_lead_caller_and_agy_as_lead_successor_worker(tmp_path, monkeypatch):
    for k in cl.AGENT_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(cc, "_ppid_chain", lambda *a: [os.getpid()])
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("", []))
    monkeypatch.setattr(cc, "_read_registry", lambda: [])

    # Sandboxed agy command is NEVER the operator
    sid = "9999aaaa-0000-4000-8000-000000000001"
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", sid)
    assert cl.caller() == (sid, "agy", False)
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.setenv("ANTIGRAVITY_AGENT", "1")
    assert cl.caller()[2] is False
    monkeypatch.delenv("ANTIGRAVITY_AGENT")

    # agy as lead, successor, worker; GRAPH_HARNESSES still enforced
    live = [
        {"sessionId": "agy-lead-1111", "name": "agy:agy-lead", "harness": "agy", "status": "idle"},
        {"sessionId": "agy-succ-2222", "name": "agy:agy-succ", "harness": "agy", "status": "idle"},
        {"sessionId": "agy-work-3333", "name": "agy:agy-work", "harness": "agy", "status": "busy"},
    ]
    monkeypatch.setattr(cc, "_read_registry", lambda: list(live))
    monkeypatch.setattr(cc, "_live_sessions", lambda harness=None: list(live))
    monkeypatch.setattr(cc, "_bus_enabled", lambda ns: False)
    monkeypatch.setattr(cc, "_recent_expired", lambda limit=None: [])
    db = str(tmp_path / "lead.db")

    def run(*args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cc.cmd_concord(["--db", db, *args]) or 0
        return rc, out.getvalue() + err.getvalue()

    assert run("lead", "grant", "docs", "agy:agy-lead", "--successor", "agy:agy-succ",
               "--worker", "agy:agy-work=author", *SAID)[0] == 0
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "agy-lead-1111")
    assert run("lead", "handoff", "docs")[0] == 0
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "agy-succ-2222")
    listed = json.loads(run("lead", "list", "--json")[1])
    assert listed[0]["session"] == "agy-succ-2222" and listed[0]["harness"] == "agy"
    assert "agy-work-3333" in listed[0]["workers"]
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID")
    monkeypatch.setattr(cl, "GRAPH_HARNESSES", {"restricted": ("opencode",)})
    assert run("lead", "grant", "restricted", "agy:agy-lead", *SAID)[0] == 1


# ── Point 7: concord tree shows agy pane and waiting state ──────────────────────────

def test_concord_tree_shows_agy_pane_and_waiting_state(tmp_path, monkeypatch):
    folder = tmp_path / "graphs"
    folder.mkdir()
    monkeypatch.setenv("GAIUS_GRAPHS", str(folder))
    rows = [
        {"sessionId": "agy-wait-1111", "name": "agy:agy-wait", "harness": "agy",
         "status": "waiting", "pid": 8101, "alive": True},
        {"sessionId": "agy-busy-2222", "name": "agy:agy-busy", "harness": "agy",
         "status": "busy", "pid": 8102, "alive": True},
    ]
    monkeypatch.setattr(cc, "_read_registry", lambda: list(rows))
    monkeypatch.setattr(cc, "_ppid_chain", lambda pid=None, limit=24: [pid, pid - 100])
    monkeypatch.setattr(ct, "_tmux", lambda: [
        ("pane-wait", "8001", "agy", "agy"),
        ("pane-busy", "8002", "agy", "agy"),
    ])
    monkeypatch.setattr(cl, "caller", lambda: ("", "", True))
    (folder / "demo.yaml").write_text(
        "name: demo\nnodes:\n  - id: reviewer\n    role: reviewer\n    tmux: pane-wait\n"
        "  - id: builder\n    role: author\n    tmux: pane-busy\n"
    )
    conn = cc.init_concord(str(tmp_path / "tree.db"))
    report = ct.build(conn)
    conn.close()
    nodes = {n["id"]: n for n in report["unled"][0]["nodes"]}
    assert nodes["reviewer"]["live"] == "waiting" and nodes["reviewer"]["pane"] == "pane-wait"
    assert nodes["builder"]["live"] == "working" and nodes["builder"]["pane"] == "pane-busy"
    rendered = ct.render(report, 100, False)
    assert "reviewer · waiting · pane-wait" in rendered


# ── Point 11: msg send refusal, stale hooks warning, idle line, --wake ──────────────

def test_msg_send_refuses_left_out_warns_stale_hooks_and_idle_wake_lines(tmp_path, monkeypatch, capsys):
    lab = tmp_path / "lab"
    work = tmp_path / "work"
    lab.mkdir()
    work.mkdir()
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"retire:\n  exclude_dirs:\n    agy: [{lab}]\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("GAIUS_CONFIG", str(cfg))
    monkeypatch.setattr(_core, "_GAIUS_CONFIG_FILE", cfg)
    monkeypatch.setattr(_core, "_gaius_cfg", _core._load_gaius_config())
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")

    agy_dir = tmp_path / "agy"
    agy_dir.mkdir()
    monkeypatch.setenv("GAIUS_AGY_DIR", str(agy_dir))
    hooks_file = tmp_path / ".gemini" / "config" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)
    hooks_file.write_text("{}")

    # Real child process for /proc/<pid>/stat start-time check
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        sid_ok = "aaaa1111-0000-4000-8000-000000000001"
        sid_lab = "bbbb2222-0000-4000-8000-000000000002"
        sid_bad = "cccc3333-0000-4000-8000-000000000003"
        sid_mark = "dddd4444-0000-4000-8000-000000000004"
        sid_new = "eeee5555-0000-4000-8000-000000000005"
        _make_db(agy_dir, [
            (sid_ok, "", "CASCADE_RUN_STATUS_IDLE", 0, 0, "", json.dumps([work.as_uri()])),
            (sid_lab, "", "CASCADE_RUN_STATUS_IDLE", 0, 0, "", json.dumps([lab.as_uri()])),
            (sid_bad, "", "CASCADE_RUN_STATUS_IDLE", 0, 0, "", "[]"),
            (sid_mark, "", "CASCADE_RUN_STATUS_IDLE", 0, 0, "", json.dumps([work.as_uri()])),
        ])
        (tmp_path / ".gaius" / "agy-left-out").mkdir(parents=True)
        (tmp_path / ".gaius" / "agy-left-out" / sid_mark).touch()

        live = [
            {"sessionId": "claude-sender", "name": "sender", "harness": "claude", "status": "busy", "pid": 0},
            {"sessionId": sid_ok, "name": "agy:aaaa1111", "harness": "agy", "status": "idle", "pid": child.pid},
            {"sessionId": sid_lab, "name": "agy:bbbb2222", "harness": "agy", "status": "idle", "pid": child.pid},
            {"sessionId": sid_bad, "name": "agy:cccc3333", "harness": "agy", "status": "idle", "pid": child.pid},
            {"sessionId": sid_mark, "name": "agy:dddd4444", "harness": "agy", "status": "idle", "pid": child.pid},
            {"sessionId": sid_new, "name": "agy:eeee5555", "harness": "agy", "status": "busy", "pid": child.pid},
        ]
        monkeypatch.setattr(cc, "_live_sessions", lambda harness=None: list(live))
        monkeypatch.setattr(cc, "_read_registry", lambda: list(live))
        monkeypatch.setattr(cc, "_self_session", lambda: ("claude-sender", 0, "sender"))
        db = str(tmp_path / "c.db")
        cc.init_concord(db).close()

        def send(to, wake=False):
            capsys.readouterr()
            rc = cc._concord_msg_send(argparse.Namespace(
                db=db, to=to, body="hello", urgent=False, reply_to="", json=False, wake=wake))
            return rc, capsys.readouterr()

        # Left-out and unindexed sessions refused with reason and nothing stored
        for target, why in ((sid_lab, "retire.exclude_dirs.agy"),
                            (sid_bad, "folder or parent cannot be read"),
                            (sid_mark, "agy-left-out"),
                            (sid_new, "does not list this session")):
            rc, cap = send(target)
            assert rc == 1 and why in cap.err
            if target == sid_new:
                assert "first turn" in cap.err and "no session with this id" not in cap.err
        conn = cc.init_concord(db)
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
        conn.close()

        # Window started AFTER hooks.json mtime -> sent, idle line mentions msg wait, NO stale warning
        old_mtime = time.time() - 3600
        os.utime(hooks_file, (old_mtime, old_mtime))
        rc, cap = send(sid_ok)
        assert rc == 0
        assert "next prompt" in cap.out and "gaius concord msg wait" in cap.out
        assert "restarted" not in cap.err

        # Window started BEFORE hooks.json mtime -> sent WITH restart warning
        future_mtime = time.time() + 3600
        os.utime(hooks_file, (future_mtime, future_mtime))
        rc, cap = send(sid_ok)
        assert rc == 0
        assert "restarted" in cap.err

        # --wake on agy says the same and returns 3 (as for Claude)
        rc, cap = send(sid_ok, wake=True)
        assert rc == 3
        assert "next prompt" in cap.err and "gaius concord msg wait" in cap.err
    finally:
        child.terminate()
        child.wait(timeout=5)
