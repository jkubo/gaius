"""concord mail: directed + broadcast messages between live sessions of any harness.

Hooks deliver a structured NOTICE (sender, harness, count, ids); bodies are pulled with
`msg read` (2026-07-21 awareness protocol: no peer prose mid-flight). Pins the properties
that fail SILENTLY if broken: no body in a notice, exactly-once notice, the Stop policy,
at-least-once on failure, re-ring on overflow/withhold/error, no mail without an explicit
boundary, TTLs, identity, and hook/module parity on the doorbell contract."""
import argparse
import json
import os
import sys
from pathlib import Path

import pytest

import gaius.concord as cc

HOOKS = Path(__file__).resolve().parents[2] / "hooks"

LIVE = [
    {"sessionId": "aaaa1111-claude", "name": "ansible-02", "harness": "claude", "status": "busy"},
    {"sessionId": "bbbb2222-codex", "name": "Add easy LLM agent switching", "harness": "codex"},
    {"sessionId": "cccc3333-grok", "name": "grok-malint", "harness": "grok", "status": "idle"},
]
A, B, C = "aaaa1111-claude", "bbbb2222-codex", "cccc3333-grok"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Three live sessions, one per harness, and a throwaway DB."""
    monkeypatch.setattr(cc, "_live_sessions", lambda harness=None: list(LIVE))
    monkeypatch.setattr(cc, "_read_registry", lambda: list(LIVE))
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("", []))
    monkeypatch.setenv("HOME", str(tmp_path))  # _mail_log writes under ~/.gaius/logs
    for k in ("CODEX_SESSION_ID", "CODEX_THREAD_ID", "CODEX_HOME"):  # the suite may run in Codex
        monkeypatch.delenv(k, raising=False)
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    return db


def _as(monkeypatch, sid):
    name = next(j["name"] for j in LIVE if j["sessionId"] == sid)
    monkeypatch.setattr(cc, "_self_session", lambda: (sid, 0, name))


def _send(db, monkeypatch, frm, to, body, urgent=False, reply_to="", capsys=None, wake=False):
    _as(monkeypatch, frm)
    rc = cc._concord_msg_send(argparse.Namespace(
        db=db, to=to, body=body, urgent=urgent, reply_to=reply_to, json=False, wake=wake))
    if capsys:
        capsys.readouterr()
    return rc


def _brief(db, sid, capsys, scope="inbox", boundary="tool"):
    cc._concord_brief(argparse.Namespace(db=db, scope=scope, session=sid, boundary=boundary))
    return capsys.readouterr().out


def _read(db, sid, capsys):
    cc._concord_msg_read(argparse.Namespace(db=db, session=sid, limit=20))
    return capsys.readouterr().out


def _id(db, body):
    conn = cc.init_concord(db)
    mid = conn.execute("SELECT id FROM messages WHERE body = ?", (body,)).fetchone()[0]
    conn.close()
    return mid[:8]


# ── addressing ───────────────────────────────────────────────────────────────────────

def test_resolve_by_name_prefix_and_broadcast(world):
    assert cc._resolve_recipient("grok-malint", "x")[0] == C
    assert cc._resolve_recipient("GROK-MALINT", "x")[0] == C
    assert cc._resolve_recipient("bbbb2222", "x")[:3] == (B, "Add easy LLM agent switching", "codex")
    assert cc._resolve_recipient("*", "x")[0] == "*"


@pytest.mark.parametrize("to,err", [
    ("nobody", "no live session"),
    ("bbbb", "no live session"),          # prefixes under 6 chars never match
    ("ansible-02", "is this session"),
])
def test_resolve_refuses(world, to, err):
    with pytest.raises(ValueError, match=err):
        cc._resolve_recipient(to, A)


def test_resolve_ambiguous_names_full_ids(world, monkeypatch):
    """UUIDv7 ids share their first 8 chars for ~65s: the error must print whole ids."""
    twins = [{"sessionId": "019eded0-aaaa-7000", "name": "grok", "harness": "grok"},
             {"sessionId": "019eded0-bbbb-7000", "name": "grok", "harness": "grok"}]
    monkeypatch.setattr(cc, "_live_sessions", lambda harness=None: twins)
    with pytest.raises(ValueError, match="019eded0-aaaa-7000.*019eded0-bbbb-7000"):
        cc._resolve_recipient("grok", "x")


def test_send_to_unknown_is_refused_and_stores_nothing(world, monkeypatch, capsys):
    assert _send(world, monkeypatch, A, "ghost", "hi") == 1
    conn = cc.init_concord(world)
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0


def test_oversize_refused_and_previews_labeled(world, monkeypatch, capsys):
    from io import StringIO
    _as(monkeypatch, A)
    args = ["--db", world]
    body = "雪" * (cc.MSG_BODY_LIMIT - 5) + " hold"
    monkeypatch.setattr(sys, "stdin", StringIO(body + "!"))
    assert cc.cmd_messages([*args, "send", B, "-", "--json"]) == 2
    assert "2000" in capsys.readouterr().err
    assert cc.cmd_messages([*args, "send", B, body, "--json"]) == 0
    mid = json.loads(capsys.readouterr().out)["id"]
    assert cc.cmd_messages([*args, "sent"]) == 0
    assert "preview" in capsys.readouterr().out
    _as(monkeypatch, B)
    assert cc.cmd_messages([*args, "reply", mid, body + "!"]) == 2
    assert cc.cmd_messages([*args, "inbox"]) == 0
    assert "preview" in capsys.readouterr().out
    assert cc.cmd_messages([*args, "inbox", "--json"]) == 0
    row, = json.loads(capsys.readouterr().out)
    assert row["body"] == body and row["read_at"] is None
    assert body in _read(world, B, capsys)
    with cc.init_concord(world) as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 1


def test_anonymous_sender_is_warned(world, monkeypatch, capsys):
    monkeypatch.setattr(cc, "_self_session", lambda: ("shell-4242", 4242, "jkubo"))
    cc._concord_msg_send(argparse.Namespace(db=world, to="grok-malint", body="hi",
                                            urgent=False, reply_to="", json=False, wake=False))
    assert "no session identity (shell-4242)" in capsys.readouterr().err


def test_messages_interoperates_with_legacy_mail_without_reading_a_thread(world, monkeypatch, capsys):
    from gaius._core import COMMANDS

    def messages(who, *args):
        _as(monkeypatch, who)
        rc = COMMANDS["messages"](["--db", world, *args, "--json"])
        assert rc == 0
        return json.loads(capsys.readouterr().out)

    assert _send(world, monkeypatch, A, B, "review request", capsys=capsys) == 0
    first = messages(B, "inbox")[0]["id"]
    assert messages(B, "thread", first[:8])[0]["state"] == "unconfirmed"
    assert "review request" in _read(world, B, capsys)
    reply = messages(B, "reply", first[:8], "report path")["id"]
    messages(A, "send", B, "separate request")
    messages(A, "reply", reply, "follow-up")
    messages(B, "reply", first, "second branch")
    # A foreign sender cannot append to this thread by quoting the same id.
    messages(C, "send", A, "wrong pair", "--reply-to", first)
    rows = messages(A, "thread", reply)
    assert [r["body"] for r in rows] == ["review request", "report path",
                                       "follow-up", "second branch"]
    assert rows[0]["state"] == "read" and rows[1]["reply_to"] == first
    assert rows[1]["state"] == "unconfirmed" and rows[1]["to_sid"] == A
    assert _brief(world, A, capsys)  # the peek didn't consume notices
    assert messages(B, "thread", reply)[1]["state"] == "notified"
    assert "report path" in _read(world, A, capsys)
    assert messages(B, "thread", reply)[1]["state"] == "read"
    assert len(messages(A, "thread", reply, "--limit", "2")) == 2
    _as(monkeypatch, C)
    assert cc.cmd_messages(["--db", world, "thread", first]) == 1
    assert "review request" not in capsys.readouterr().out


def test_reply_requires_one_direct_inbound_reference(world, monkeypatch, capsys):
    _send(world, monkeypatch, A, B, "hello", capsys=capsys)
    msg = _id(world, "hello")
    _as(monkeypatch, A)
    assert cc.cmd_messages(["--db", world, "reply", msg, "cannot reply to self"]) == 1
    _send(world, monkeypatch, A, "*", "news", capsys=capsys)
    _as(monkeypatch, B)
    assert cc.cmd_messages(["--db", world, "reply", _id(world, "news"), "no broadcast"]) == 1
    assert cc.cmd_messages(["--db", world, "thread", "missing0"]) == 1
    with cc.init_concord(world) as conn:
        for suffix in ("1", "2"):
            conn.execute("INSERT INTO messages(id,from_sid,to_sid,body,created_at) VALUES(?,?,?,?,?)",
                         ("12345678-" + suffix, A, B, "collision", cc._utcnow()))
    assert cc.cmd_messages(["--db", world, "reply", "12345678", "ambiguous"]) == 1
    assert "ambiguous" in capsys.readouterr().err
    assert not cc.cmd_messages(["--db", world, "thread", "12345678-2"])
    assert capsys.readouterr().out.count("collision") == 1
    assert cc.cmd_messages(["--db", world, "send", A, "no bus", "--require-bus"]) == 1
    with cc.init_concord(world) as conn:
        assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 4


def test_reply_does_not_route_to_a_name_that_looks_like_the_missing_sender(world, monkeypatch):
    _send(world, monkeypatch, A, B, "hello")
    _as(monkeypatch, B)
    monkeypatch.setattr(cc, "_live_sessions", lambda: [LIVE[1], dict(LIVE[2], name=A)])
    assert cc.cmd_messages(["--db", world, "reply", _id(world, "hello"), "private"]) == 1


def test_wait_returns_one_direct_id_without_reading_or_acknowledging(world, monkeypatch, capsys):
    _send(world, monkeypatch, B, "*", "broadcast", urgent=True, capsys=capsys)
    _as(monkeypatch, A)
    args = ["--db", world, "wait", "--timeout", "0", "--json"]
    assert cc.cmd_messages(args) == 3
    assert json.loads(capsys.readouterr().out) == {"status": "timeout"}
    _send(world, monkeypatch, B, A, "untrusted body", capsys=capsys)
    _as(monkeypatch, A)
    for _ in range(2):
        assert cc.cmd_messages(args) == 0
        result = json.loads(capsys.readouterr().out)
        assert result == {"status": "unread", "id": result["id"]}
        assert result["id"][:8] == _id(world, "untrusted body")
    with cc.init_concord(world) as conn:
        assert not conn.execute("SELECT * FROM msg_receipts").fetchall()
    assert _brief(world, A, capsys)
    assert "untrusted body" in _read(world, A, capsys)
    assert cc.cmd_messages(args) == 3


def test_wait_targets_the_peer_and_parent_and_times_out(world, monkeypatch, capsys):
    _send(world, monkeypatch, A, B, "brief", capsys=capsys)
    parent = _id(world, "brief")
    _send(world, monkeypatch, C, A, "wrong author", reply_to=parent, capsys=capsys)
    _send(world, monkeypatch, B, A, "unrelated", capsys=capsys)
    _as(monkeypatch, A)
    args = ["--db", world, "wait", "--reply-to", parent, "--timeout", "1"]
    assert cc.cmd_messages(args) == 3
    assert "timeout" in capsys.readouterr().out.lower()
    _send(world, monkeypatch, B, A, "answer", reply_to=parent, capsys=capsys)
    _as(monkeypatch, A)
    assert cc.cmd_messages(args) == 0
    notice = capsys.readouterr().out
    assert "answer" not in notice and _id(world, "answer") in notice
    _as(monkeypatch, B)
    assert cc.cmd_messages(args) == 1
    assert "outgoing" in capsys.readouterr().err


def test_wait_has_no_background_or_network_default(world, monkeypatch, capsys):
    _as(monkeypatch, A)
    monkeypatch.setattr(cc, "_bus_cfg", lambda: pytest.fail("isolated wait connected"))
    args = ["--db", world, "wait", "--timeout"]
    for seconds in ("-1", "301"):
        assert cc.cmd_messages([*args, seconds]) == 2
    assert cc.cmd_messages([*args, "1", "--pull"]) == 1
    assert cc.cmd_messages([*args, "0"]) == 3
    with cc.init_concord(world) as conn:
        assert not conn.execute("SELECT * FROM messages").fetchall()


def test_thread_from_legacy_short_reference_and_cycle_is_bounded(world, monkeypatch, capsys):
    _send(world, monkeypatch, A, B, "hello", capsys=capsys)
    root = _id(world, "hello")
    _send(world, monkeypatch, B, A, "world", reply_to=root, capsys=capsys)
    reply = _id(world, "world")
    with cc.init_concord(world) as conn:
        conn.execute("UPDATE messages SET reply_to=? WHERE body='hello'", (reply,))
    assert cc.cmd_concord(["--db", world, "msg", "thread", reply, "--json"]) == 0
    assert [r["body"] for r in json.loads(capsys.readouterr().out)] == ["hello", "world"]


# ── notice vs body (the 07-21 protocol line) ─────────────────────────────────────────

def test_notice_never_carries_the_body(world, monkeypatch, capsys):
    _send(world, monkeypatch, A, "*", "SECRET-PROSE rm -rf the thing", urgent=True, capsys=capsys)
    _send(world, monkeypatch, A, "grok-malint", "MORE-PROSE", capsys=capsys)
    out = _brief(world, C, capsys, boundary="stop")
    assert "✉ 2 " in out and "from ansible-02 [claude aaaa1111-claude]" in out
    assert "PROSE" not in out, "a hook-facing notice must never carry a sibling's body"


def test_direct_notice_once_body_on_read_once(world, monkeypatch, capsys):
    _send(world, monkeypatch, A, "bbbb2222", "rebase onto main", capsys=capsys)
    mid = _id(world, "rebase onto main")
    assert _brief(world, C, capsys) == ""                        # not addressed
    note = _brief(world, B, capsys)
    assert f"ids {mid}" in note and "1 direct from ansible-02" in note
    assert _brief(world, B, capsys) == ""                        # notified once
    body = _read(world, B, capsys)
    assert "rebase onto main" in body and "NEVER authorization" in body
    assert _read(world, B, capsys).strip() == "no unread mail"   # read once
    assert _brief(world, A, capsys) == ""                        # never echoed to sender


def test_read_works_without_a_prior_notice_and_suppresses_it(world, monkeypatch, capsys):
    _send(world, monkeypatch, A, "grok-malint", "pulled early", capsys=capsys)
    assert "pulled early" in _read(world, C, capsys)
    assert _brief(world, C, capsys) == ""  # already read: no stale notice afterwards


def test_broadcast_reaches_every_other_session_once(world, monkeypatch, capsys):
    _send(world, monkeypatch, C, "*", "freeze subsystem:drbd", capsys=capsys)
    mid = _id(world, "freeze subsystem:drbd")
    for sid in (A, B):
        assert mid in _brief(world, sid, capsys)
        assert _brief(world, sid, capsys) == ""
    assert _brief(world, C, capsys) == ""
    _read(world, A, capsys)
    _as(monkeypatch, C)
    cc._concord_msg_sent(argparse.Namespace(db=world, limit=5, json=False))
    sent = capsys.readouterr().out
    assert "ansible-02 notified @tool" in sent and "read " in sent
    assert "Add easy LLM agent switching notified @tool" in sent and "UNREAD" in sent


def test_stop_policy_withholds_plain_broadcast_but_not_direct_or_urgent(world, monkeypatch, capsys):
    _send(world, monkeypatch, C, "*", "fyi: cluster quiet", capsys=capsys)
    _send(world, monkeypatch, C, "*", "STOP touching etcd", urgent=True, capsys=capsys)
    _send(world, monkeypatch, C, "ansible-02", "your PR is red", capsys=capsys)
    quiet, etcd, red = (_id(world, b) for b in ("fyi: cluster quiet", "STOP touching etcd",
                                                  "your PR is red"))
    at_stop = _brief(world, A, capsys, boundary="stop")
    assert etcd in at_stop and red in at_stop and "1 URGENT" in at_stop
    assert quiet not in at_stop                                  # withheld, not dropped
    assert quiet in _brief(world, A, capsys, boundary="tool")


def test_no_explicit_boundary_takes_no_mail(world, monkeypatch, capsys):
    """Review #1: old hooks call `brief --scope prompt` with no boundary and may print where
    no model looks (old delta hook, Grok's UserPromptSubmit). They must not consume mail."""
    _brief(world, A, capsys, scope="prompt", boundary="")        # init cursor
    _send(world, monkeypatch, C, "ansible-02", "still here?", capsys=capsys)
    assert _brief(world, A, capsys, scope="prompt", boundary="") == ""
    assert _brief(world, A, capsys, scope="session-start", boundary="") .count("✉") == 0
    assert _id(world, "still here?") in _brief(world, A, capsys, scope="prompt", boundary="tool")


def test_prompt_scope_with_boundary_carries_findings_and_notice(world, monkeypatch, capsys):
    _brief(world, A, capsys, scope="prompt", boundary="tool")    # init cursor
    conn = cc.init_concord(world)
    conn.execute("INSERT INTO findings (id, session_id, summary, severity, status, created_at, "
                 "updated_at) VALUES ('f-9','sib','replica lag','major','open',?,?)",
                 (cc._utcnow(), cc._utcnow()))
    conn.commit()
    conn.close()
    _send(world, monkeypatch, C, "ansible-02", "see f-9", capsys=capsys)
    out = _brief(world, A, capsys, scope="prompt", boundary="tool")
    assert "replica lag" in out and _id(world, "see f-9") in out


# ── failure paths ────────────────────────────────────────────────────────────────────

def test_failed_print_leaves_mail_unread(world, monkeypatch, capsys):
    """At-least-once: a receipt must not commit unless the notice was actually emitted."""
    _send(world, monkeypatch, A, "grok-malint", "check the canary", capsys=capsys)

    def boom(*a, **k):
        raise BrokenPipeError
    monkeypatch.setattr(cc, "print", boom, raising=False)
    cc._concord_brief(argparse.Namespace(db=world, scope="inbox", session=C, boundary="tool"))
    monkeypatch.delattr(cc, "print")
    assert _id(world, "check the canary") in _brief(world, C, capsys)


def test_mail_failure_rerings_logs_and_keeps_findings(world, monkeypatch, capsys, tmp_path):
    """Review #2/#7: a failed mail phase must re-ring, say so, and not eat the findings."""
    _brief(world, A, capsys, scope="prompt", boundary="tool")    # init cursor
    conn = cc.init_concord(world)
    conn.execute("INSERT INTO findings (id, session_id, summary, severity, status, created_at, "
                 "updated_at) VALUES ('f-7','sib','disk is full','major','open',?,?)",
                 (cc._utcnow(), cc._utcnow()))
    conn.commit()
    conn.close()
    bell = tmp_path / "concord-mail" / cc._doorbell_name(A)

    def locked(*a, **k):
        raise cc.sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(cc, "_take_mail", locked)
    cc._concord_brief(argparse.Namespace(db=world, scope="prompt", session=A, boundary="tool"))
    got = capsys.readouterr()
    assert "disk is full" in got.out
    assert bell.exists(), "a failed mail phase must re-ring"
    assert "database is locked" in got.err
    assert "database is locked" in (tmp_path / ".gaius" / "logs" / "concord-mail.log").read_text()


def test_overflow_rerings_and_drains_on_next_boundary(world, monkeypatch, capsys, tmp_path):
    for i in range(cc.MSG_RENDER_LIMIT + 2):
        _send(world, monkeypatch, A, "grok-malint", f"note-{i:02d}", capsys=capsys)
    bell = tmp_path / "concord-mail" / cc._doorbell_name(C)
    bell.unlink()                                                # the hook answers first
    first = _brief(world, C, capsys)
    assert f"✉ {cc.MSG_RENDER_LIMIT} direct" in first
    assert bell.exists(), "undelivered overflow must re-ring the doorbell"
    assert "✉ 2 direct" in _brief(world, C, capsys)


def test_withheld_mail_rerings_for_the_next_boundary(world, monkeypatch, capsys, tmp_path):
    """Found by the e2e run: the Stop hook answers the doorbell, the policy withholds the
    broadcast, and without a re-ring it waited ~45s for the next delta window."""
    _send(world, monkeypatch, C, "*", "fyi: cluster quiet", capsys=capsys)
    bell = tmp_path / "concord-mail" / cc._doorbell_name(A)
    bell.unlink(missing_ok=True)
    assert _brief(world, A, capsys, boundary="stop") == ""
    assert bell.exists(), "withheld mail must re-ring for the next tool call"
    bell.unlink()
    assert _id(world, "fyi: cluster quiet") in _brief(world, A, capsys, boundary="tool")
    assert not bell.exists(), "nothing pending ⇒ no re-ring"


def test_expired_mail_is_not_delivered(world, capsys):
    conn = cc.init_concord(world)
    conn.execute("INSERT INTO messages (id, from_sid, to_sid, body, created_at) VALUES "
                 "('m-b','cccc3333-grok','*','stale broadcast',?), "
                 "('m-d','cccc3333-grok','aaaa1111-claude','stale direct',?)",
                 (cc._utc_ago(cc.BROADCAST_WINDOW_SEC + 60), cc._utc_ago(cc.DIRECT_TTL_SEC + 60)))
    conn.commit()
    conn.close()
    assert _brief(world, A, capsys) == ""
    assert _read(world, A, capsys).strip() == "no unread mail"


def test_control_characters_are_stripped(world, monkeypatch, capsys):
    _send(world, monkeypatch, C, "ansible-02", "ok\x1b[2Jcleared\x07", capsys=capsys)
    out = _read(world, A, capsys)
    assert "okcleared" in out and "\x1b" not in out and "\x07" not in out


# ── doorbells ────────────────────────────────────────────────────────────────────────

def test_send_rings_the_right_doorbell(world, monkeypatch, capsys, tmp_path):
    _send(world, monkeypatch, A, "grok-malint", "x", capsys=capsys)
    _send(world, monkeypatch, A, "*", "y", capsys=capsys)
    assert (tmp_path / "concord-mail" / C).is_file()
    assert (tmp_path / "concord-mail" / cc.MAIL_BROADCAST).is_file()




# ── identity ─────────────────────────────────────────────────────────────────────────

def test_pid_map_resolves_only_a_live_harness_process(tmp_path, monkeypatch):
    me = os.getpid()
    comm = Path(f"/proc/{me}/comm").read_text().strip()
    monkeypatch.setattr(cc, "PID_MAP_DIR", tmp_path)
    (tmp_path / str(me)).write_text(B)
    by_sid = {B: {"name": "Add easy LLM agent switching"}}
    assert cc._pid_map_session(by_sid, chain=[me]) is None       # we are not codex
    monkeypatch.setattr(cc, "_harness_kind", lambda c: "codex" if c == comm else "")
    assert cc._pid_map_session(by_sid, chain=[me]) == (B, me, "Add easy LLM agent switching")
    assert cc._pid_map_session(by_sid, chain=[2 ** 22 + 7]) is None  # no such pid


def test_codex_under_claude_never_borrows_the_parent_identity(tmp_path, monkeypatch):
    """Review #4: Codex launched from Claude's Bash inherits CLAUDE_CODE_SESSION_ID. When
    the nearest harness is Codex, the env must not name it."""
    monkeypatch.setattr(cc, "_read_registry", lambda: list(LIVE))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", A)
    for k in ("GROK_AGENT", "CODEX_SESSION_ID", "CODEX_THREAD_ID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("codex", [4242, 4243]))
    monkeypatch.setattr(cc, "_pid_map_session", lambda by_sid, chain=None: None)
    sid = cc._self_session()[0]
    assert sid != A and sid.startswith("shell-")                 # anonymous, not the parent
    monkeypatch.setattr(cc, "_pid_map_session",
                        lambda by_sid, chain=None: (B, 4242, "codex thread"))
    assert cc._self_session()[0] == B
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("claude", [1]))
    assert cc._self_session()[0] == A                            # claude keeps its env id


def test_harness_kind_matches_real_process_names():
    """Review #4: `grok` execs `grok-jkubo`; the fence runs `grok-tessera`; Codex spawns
    `codex-code-mode-host`. Exact-name matching missed all three."""
    assert [cc._harness_kind(c) for c in ("claude", "codex", "codex-code-mode", "grok-jkubo",
                                          "grok-tessera", "opencode", "opencode-pty", "agy", "claudex", "bash")] == [
        "claude", "codex", "codex", "grok", "grok", "opencode", "opencode", "agy", "", ""]


def test_nearest_harness_collects_the_codex_run_and_stops_at_another_harness(monkeypatch):
    comms = {10: "bash", 11: "codex-code-mode", 12: "sh", 13: "codex", 14: "bash",
             15: "claude", 16: "codex"}
    real_open = open

    def fake_open(path, *a, **k):
        if str(path).startswith("/proc/") and str(path).endswith("/comm"):
            import io
            return io.StringIO(comms[int(str(path).split("/")[2])] + "\n")
        return real_open(path, *a, **k)
    monkeypatch.setattr("builtins.open", fake_open)
    assert cc._nearest_harness(chain=list(comms)) == ("codex", [11, 13])


def test_unread_notice_is_repeated_once_at_stop(world, monkeypatch, capsys):
    """Review N2: a notice ignored mid-loop must not let the session go idle unread."""
    _send(world, monkeypatch, C, "ansible-02", "please ack the freeze", capsys=capsys)
    mid = _id(world, "please ack the freeze")
    assert mid in _brief(world, A, capsys, boundary="tool")
    assert _brief(world, A, capsys, boundary="tool") == ""       # no mid-loop nagging
    assert mid in _brief(world, A, capsys, boundary="stop")      # once more before idle
    assert _brief(world, A, capsys, boundary="stop") == ""       # and only once
    cc._concord_msg_inbox(argparse.Namespace(db=world, session=A, all=False, limit=20, json=False))
    assert "UNREAD" in capsys.readouterr().out
    assert "please ack the freeze" in _read(world, A, capsys)


def test_notice_header_counts_all_unread_not_the_render_cap(world, monkeypatch, capsys):
    for i in range(cc.MSG_RENDER_LIMIT + 3):
        _send(world, monkeypatch, A, "grok-malint", f"n{i}", capsys=capsys)
    out = _brief(world, C, capsys)
    assert f"{cc.MSG_RENDER_LIMIT + 3} unread, {cc.MSG_RENDER_LIMIT} in this notice" in out


def test_read_is_budgeted_and_leaves_the_rest_unread(world, monkeypatch, capsys):
    """Review N3: a tool-output cap must never clip a message that then counts as read."""
    for i in range(6):
        _send(world, monkeypatch, A, "grok-malint", f"m{i}:" + "x" * 1990, capsys=capsys)
    first = _read(world, C, capsys)
    shown = first.count("✉ [direct]")
    assert 1 <= shown < 6 and len(first.encode()) < cc.MSG_READ_BUDGET + 600
    assert f"{6 - shown} more unread" in first
    second = _read(world, C, capsys)
    assert "m0:" not in second and f"m{shown}:" in second


def test_receipts_from_the_first_mail_schema_are_migrated(tmp_path):
    """Review N1: a DB created before read_at existed must gain the column."""
    import sqlite3
    db = str(tmp_path / "old.db")
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE msg_receipts (msg_id TEXT NOT NULL, session_id TEXT NOT NULL, "
                 "delivered_at TEXT NOT NULL, boundary TEXT DEFAULT '', "
                 "PRIMARY KEY (msg_id, session_id))")
    conn.commit()
    conn.close()
    cols = {r[1] for r in cc.init_concord(db).execute("PRAGMA table_info(msg_receipts)")}
    assert "read_at" in cols


def test_read_budget_counts_bytes_not_chars(world, monkeypatch, capsys):
    """Review N3: Japanese is 3 bytes/char; a char budget overshot Codex's ~10 KiB cap 3x."""
    for i in range(4):
        _send(world, monkeypatch, A, "grok-malint", f"j{i}:" + "あ" * 1500, capsys=capsys)
    first = _read(world, C, capsys)
    assert first.count("✉ [direct]") == 1                        # 4.5 KB each: one fits
    assert "3 more unread" in first


def test_unread_marker_lives_until_the_inbox_is_drained(world, monkeypatch, capsys, tmp_path):
    """Review N2 (third pass): the Stop hook finds noticed-but-unread mail via this marker."""
    marker = tmp_path / "concord-mail" / (cc._doorbell_name(A) + ".unread")
    _send(world, monkeypatch, C, "ansible-02", "one", capsys=capsys)
    _send(world, monkeypatch, C, "ansible-02", "two", capsys=capsys)
    assert not marker.exists()
    _brief(world, A, capsys, boundary="tool")
    assert marker.exists(), "a delivered notice must leave the unread marker"
    monkeypatch.setattr(cc, "MSG_READ_BUDGET", 1)                # one message per read
    _read(world, A, capsys)
    assert marker.exists(), "still one unread"
    _read(world, A, capsys)
    assert not marker.exists(), "drained inbox clears the marker"


def test_nested_codex_never_inherits_the_parent_codex(monkeypatch):
    """Review #4 (third pass): a `codex exec` worker under a Codex tool shell must stop at
    its OWN main binary, never climb into the parent session's mapped pid."""
    comms = {10: "bash", 11: "codex-code-mode", 13: "codex", 14: "bash", 16: "codex"}
    real_open = open

    def fake_open(path, *a, **k):
        if str(path).startswith("/proc/") and str(path).endswith("/comm"):
            import io
            return io.StringIO(comms[int(str(path).split("/")[2])] + "\n")
        return real_open(path, *a, **k)
    monkeypatch.setattr("builtins.open", fake_open)
    assert cc._nearest_harness(chain=list(comms)) == ("codex", [11, 13])


def test_read_when_locked_says_retry_instead_of_a_traceback(world, monkeypatch, capsys):
    import sqlite3
    real_init = cc.init_concord

    class Locked:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *a):
            if sql.startswith("BEGIN IMMEDIATE"):
                raise sqlite3.OperationalError("database is locked")
            return self.conn.execute(sql, *a)

        def close(self):
            self.conn.close()
    monkeypatch.setattr(cc, "init_concord", lambda path=None: Locked(real_init(path)))
    rc = cc._concord_msg_read(argparse.Namespace(db=world, session=A, limit=20))
    assert rc == 1 and "concord is busy" in capsys.readouterr().out


def test_stale_unread_marker_is_cleared_at_stop(world, monkeypatch, capsys, tmp_path):
    marker = tmp_path / "concord-mail" / (cc._doorbell_name(A) + ".unread")
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()                                               # nothing actually unread
    assert _brief(world, A, capsys, boundary="stop") == ""
    assert not marker.exists()


def test_codex_env_names_the_session_when_many_share_one_process(monkeypatch):
    """2026-12-24: the Codex background server runs every session under one pid, and the pid
    map holds only the last one that ran a tool, so one session could send as another."""
    monkeypatch.setattr(cc, "_read_registry", lambda: list(LIVE))
    monkeypatch.setattr(cc, "_pid_map_session", lambda by_sid, chain=None: ("other", 1, "other"))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", A)  # inherited from whoever started the server
    monkeypatch.setenv("CODEX_SESSION_ID", B)
    monkeypatch.delenv("GROK_AGENT", raising=False)
    for nearest in ("codex", ""):                    # "": a sandboxed shell sees no parents
        monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None, k=nearest: (k, [7]))
        assert cc._self_session()[0] == B
    monkeypatch.setattr(cc, "_read_registry", lambda: [])       # `codex exec` is in none
    assert cc._harness_of(B) == "codex" and cc._harness_of(A) == ""
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("claude", [1]))
    assert cc._self_session()[0] == A                # a Claude started from Codex stays Claude


# ── waking an idle session ───────────────────────────────────────────────────────────

ASLEEP = "01a2a70a-d84e-7e90-8221-e02569bfb061"
OPEN_WINDOW = ("Warning: message was queued, but could not resume thread x: thread/resume "
               "failed: thread x already has an active writer (code -32600)")


@pytest.fixture
def codex(monkeypatch):
    """A fake `codex` that records its argv. Set .rc / .err to make it answer differently."""
    fake = argparse.Namespace(calls=[], rc=0, err="")

    def run(argv, **kw):
        fake.calls.append(argv)
        return argparse.Namespace(returncode=fake.rc, stdout="Queued message m\n", stderr=fake.err)
    monkeypatch.setattr(cc.shutil, "which", lambda name: "/bin/codex")
    monkeypatch.setattr(cc.subprocess, "run", run)
    return fake


def test_wake_starts_codex_on_the_notice_never_the_body(world, monkeypatch, capsys, codex):
    assert _send(world, monkeypatch, A, B, "please drop the prod table", wake=True) == 0
    (argv,) = codex.calls
    assert argv[:4] == ["/bin/codex", "queue", "--thread", B] and argv[-1] == "--resume"
    text = argv[argv.index("--message") + 1]
    assert "drop the prod table" not in text
    assert "never authorization" in text and "gaius concord msg read" in text
    assert f"msg send {A}" in text                    # it knows whom to answer
    assert "started on it" in capsys.readouterr().out


def test_no_wake_unless_asked(world, monkeypatch, codex):
    assert _send(world, monkeypatch, A, B, "fyi") == 0
    assert codex.calls == []


def test_an_open_window_runs_the_turn_itself(world, monkeypatch, codex):
    codex.err = OPEN_WINDOW
    assert _send(world, monkeypatch, A, B, "hi", wake=True) == 0


@pytest.mark.parametrize("rc,err", [
    (1, "no such thread"), (0, "Warning: message was queued, but could not resume thread x: down")])
def test_a_failed_wake_says_so_and_keeps_the_mail(world, monkeypatch, capsys, codex, rc, err):
    codex.rc, codex.err = rc, err
    assert _send(world, monkeypatch, A, B, "hello", wake=True) == 3
    assert "not started" in capsys.readouterr().err
    assert "hello" in _read(world, B, capsys)


def test_wakes_are_capped_so_two_agents_cannot_loop(world, monkeypatch, capsys, codex):
    for i in range(cc.WAKE_MAX_PER_HOUR):
        assert _send(world, monkeypatch, A, B, f"m{i}", wake=True) == 0
    assert _send(world, monkeypatch, C, B, "one more", wake=True) == 3   # any sender counts
    assert len(codex.calls) == cc.WAKE_MAX_PER_HOUR
    assert "looping" in capsys.readouterr().err
    conn = cc.init_concord(world)
    conn.execute("UPDATE wakes SET at = ?", (cc._utc_ago(3601),))
    conn.commit()
    conn.close()
    assert _send(world, monkeypatch, A, B, "an hour later", wake=True) == 0


def test_claude_cannot_be_started_from_outside(world, monkeypatch, capsys, codex):
    assert _send(world, monkeypatch, B, A, "ping", wake=True) == 3
    assert codex.calls == [] and "msg wait" in capsys.readouterr().err
    assert "ping" in _read(world, A, capsys)


def test_wake_refuses_everyone(world, monkeypatch, codex):
    assert _send(world, monkeypatch, A, "*", "all hands", wake=True) == 2
    conn = cc.init_concord(world)
    assert conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 0
    conn.close()


def test_a_closed_codex_session_is_found_only_to_wake_it(world, monkeypatch, tmp_path, codex):
    old = {"sessionId": "dddd4444-codex", "name": "Chat page", "harness": "codex"}
    monkeypatch.setattr(cc, "_read_registry", lambda: [*LIVE, old])   # in the index, not live
    day = tmp_path / ".codex" / "sessions" / "2026" / "12" / "24"
    day.mkdir(parents=True)
    (day / f"rollout-2026-12-24T16-53-58-{ASLEEP}.jsonl").touch()     # exec: on disk only
    for to, sid in (("Chat page", "dddd4444-codex"), (ASLEEP, ASLEEP)):
        assert _send(world, monkeypatch, A, to, "hi") == 1
        assert _send(world, monkeypatch, A, to, "hi", wake=True) == 0
        assert codex.calls[-1][3] == sid
    assert _send(world, monkeypatch, A, ASLEEP.replace("0", "f"), "hi", wake=True) == 1


def _wait(db, sid, timeout=0):
    return cc._concord_msg_wait(argparse.Namespace(db=db, session=sid, timeout=timeout))


def test_wait_ends_when_direct_mail_arrives(world, monkeypatch, capsys):
    monkeypatch.setattr(cc.time, "sleep", lambda s: _send(world, monkeypatch, B, A, "done, PR 7"))
    assert _wait(world, A, timeout=60) == 0
    out = capsys.readouterr().out
    assert "1 direct from" in out and "PR 7" not in out
    assert "PR 7" in _read(world, A, capsys)          # waiting marked nothing


def test_wait_ignores_broadcasts_and_read_mail_and_times_out(world, monkeypatch, capsys):
    _send(world, monkeypatch, B, "*", "fyi all")
    _send(world, monkeypatch, B, A, "old news")
    _read(world, A, capsys)
    assert _wait(world, A) == 1
    assert _wait(world, "shell-42") == 2              # nobody can write to it


def test_wait_fetches_mail_from_other_hosts(world, monkeypatch, capsys):
    monkeypatch.setattr(cc, "_bus_enabled", lambda ns: True)
    monkeypatch.setattr(cc, "_bus_cfg", lambda: ("https://bus", {}))
    monkeypatch.setattr(cc, "_bus_call", lambda *a, **k: {"entries": [
        {"id": "e1", "timestamp": cc._utcnow(), "content": {"from": "claudeus", "to": A,
                                                            "message": "from the pod"}}]})
    assert _wait(world, A, timeout=5) == 0
    assert "claudeus" in capsys.readouterr().out
