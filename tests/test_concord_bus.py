"""concord over the cluster bus (J 2026-10-01: the orchestrator is the agent message bus).

Pins: a session on another host is addressable and reached only through the bus; every
send is mirrored so J can watch; a bus outage never loses local mail but does refuse a
send only the bus could carry; pulled mail is idempotent by the sender's msg_id; and a
scratch --db (every test) never touches the cluster."""
import argparse
import json
import os
from pathlib import Path
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

import gaius.concord as cc

LOCAL = [
    {"sessionId": "aaaa1111-0000-4000-8000-000000000001", "name": "ansible-02",
     "harness": "claude", "status": "busy"},
    {"sessionId": "bbbb2222-0000-4000-8000-000000000002", "name": "local-codex",
     "harness": "codex"},
]
A, B = LOCAL[0]["sessionId"], LOCAL[1]["sessionId"]
R = "cccc3333-0000-4000-8000-000000000003"  # a session on another host


class FakeBus:
    """Just enough of the orchestrator: /concord/sessions, /chat/send, /chat/inbox."""

    def __init__(self):
        self.sent, self.calls, self.inbox = [], [], []
        self.sessions = [
            {"id": A, "host": "omarchy", "task": "ansible-02", "status": "active"},
            {"id": R, "host": "hnd-fwd-gpu-01", "task": "remote-worker", "status": "active",
             "repo": "detonate-api", "branch": "main"},
            {"id": "dddd4444-0000-4000-8000-000000000004", "host": "x", "task": "old",
             "status": "stale"},
        ]
        bus = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _json(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                u = urlparse(self.path)
                bus.calls.append(("GET", u.path, parse_qs(u.query), self.headers.get("X-API-Key")))
                if u.path == "/concord/sessions":
                    return self._json(200, {"sessions": bus.sessions})
                if u.path == "/chat/inbox":
                    return self._json(200, {"entries": bus.inbox})
                self._json(404, {})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                bus.calls.append(("POST", self.path, body, self.headers.get("X-API-Key")))
                if self.path == "/chat/send":
                    bus.sent.append(body)
                    return self._json(201, {"id": "entry-" + str(len(bus.sent))})
                self._json(404, {})

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def close(self):
        self.srv.shutdown()
        self.srv.server_close()


@pytest.fixture
def bus(tmp_path, monkeypatch):
    fb = FakeBus()
    monkeypatch.setattr(cc, "_live_sessions", lambda harness=None: list(LOCAL))
    monkeypatch.setattr(cc, "_read_registry", lambda: list(LOCAL))
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("", []))
    monkeypatch.setattr(cc, "_self_session", lambda: (A, 0, "ansible-02"))
    monkeypatch.setattr(cc, "_bus_cfg", lambda: (fb.url, {"Content-Type": "application/json",
                                                         "X-API-Key": "test-key"}))
    monkeypatch.setattr(cc, "_bus_enabled", lambda ns: True)
    monkeypatch.setenv("HOME", str(tmp_path))
    fb.db = str(tmp_path / "c.db")
    cc.init_concord(fb.db).close()
    yield fb
    fb.close()


def _send(db, to, body, reply_to=""):
    return cc._concord_msg_send(argparse.Namespace(
        db=db, to=to, body=body, urgent=False, reply_to=reply_to, json=False, wake=False))


def _rows(db, where="1=1", args=()):
    conn = cc.init_concord(db)
    rows = conn.execute(f"SELECT id, from_sid, to_sid, body, from_harness FROM messages WHERE {where}",
                        args).fetchall()
    conn.close()
    return rows


def test_send_to_other_host_goes_through_the_bus(bus, capsys):
    assert _send(bus.db, "remote-worker", "hello from omarchy", reply_to="prev-1") == 0
    assert len(bus.sent) == 1
    m = bus.sent[0]
    assert (m["from"], m["to"], m["message"]) == (A, R, "hello from omarchy")
    assert m["msg_id"] and m["from_name"] == "ansible-02" and m["reply_msg_id"] == "prev-1"
    assert bus.calls[-1][3] == "test-key"  # the operator key rides every bus call
    assert [r[0] for r in _rows(bus.db)] == [m["msg_id"]]  # kept locally for `msg sent`
    assert "via the cluster bus" in capsys.readouterr().out


def test_remote_send_refused_when_bus_down(bus, capsys):
    bus.sessions = bus.sessions  # roster answers, then the send path dies
    orig = cc._bus_send

    def down(*a, **k):
        raise OSError("connection refused")
    cc._bus_send = down
    try:
        assert _send(bus.db, "remote-worker", "will not arrive") == 1
    finally:
        cc._bus_send = orig
    assert _rows(bus.db) == []
    assert "bus is unreachable" in capsys.readouterr().err


def test_local_send_is_mirrored_with_the_same_id(bus):
    assert _send(bus.db, "local-codex", "same host") == 0
    (local_id, frm, to, body, _), = _rows(bus.db)
    assert (frm, to, body) == (A, B, "same host")
    assert bus.sent[0]["msg_id"] == local_id and bus.sent[0]["to"] == B


def test_local_send_survives_bus_outage(bus, capsys):
    bus.close()  # nothing listening any more
    assert _send(bus.db, "local-codex", "still delivered") == 0
    assert len(_rows(bus.db)) == 1
    assert "local only" in capsys.readouterr().out


def test_messages_optional_required_bus_keeps_the_entry_id_and_refuses_unlogged_mail(bus, monkeypatch, capsys):
    args = ["--db", bus.db, "send", B, "review", "--require-bus", "--json"]
    assert cc.cmd_messages([*args[:4], "a" * (cc.MSG_BODY_LIMIT + 1), *args[5:]]) == 2
    assert not bus.sent
    assert cc.cmd_messages(args) == 0
    sent = json.loads(capsys.readouterr().out)
    assert sent["bus_entry_id"] == "entry-1"
    assert cc.cmd_messages(["--db", bus.db, "thread", sent["id"], "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["bus_entry_id"] == "entry-1"
    with monkeypatch.context() as m:
        m.setattr(cc, "_bus_send", lambda *a: {})
        assert cc.cmd_messages(args) == 1
    bus.close()
    assert cc.cmd_messages(args) == 1
    assert len(_rows(bus.db)) == 1


@pytest.mark.parametrize("response", [{}, None, [], {"id": ""}])
def test_legacy_success_without_a_ledger_id_is_not_a_failed_send(bus, monkeypatch, capsys, response):
    calls = []

    def accept(*args):
        calls.append(args[3])
        return response

    monkeypatch.setattr(cc, "_bus_send", accept)
    for target in (R, B):
        assert cc.cmd_messages(["--db", bus.db, "send", target, "hello", "--json"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["bus"] == "on the bus" and not result["bus_entry_id"]
    assert calls == [R, B]
    assert len(_rows(bus.db)) == 2


def test_bus_registration_on_this_host_still_rings(bus, monkeypatch):
    monkeypatch.setattr(cc, "_live_sessions", lambda: LOCAL[:1])
    bus.sessions.append(dict(id=B, host=os.uname().nodename, status="active", task="author"))
    bell = Path(bus.db).parent / "concord-mail" / B
    assert not bell.exists()
    assert _send(bus.db, B, "review") == 0
    assert bell.exists()
    assert _send(bus.db, R, "remote") == 0
    assert not (bell.parent / R).exists()


def test_recipient_pull_can_win_the_local_insert_race(bus, monkeypatch, capsys):
    send = cc._bus_send

    def accept_and_pull(*args):
        response = send(*args)
        bus.inbox = [{"id": response["id"], "timestamp": cc._utcnow(),
                      "content": bus.sent[-1]}]
        assert _pull(bus.db, B) == 1
        return response

    monkeypatch.setattr(cc, "_bus_send", accept_and_pull)
    assert cc.cmd_messages(["--db", bus.db, "send", B, "review", "--require-bus", "--json"]) == 0
    mid = json.loads(capsys.readouterr().out)["id"]
    assert len(bus.sent) == len(_rows(bus.db)) == 1
    assert _pull(bus.db, B) == 0
    assert cc.cmd_messages(["--db", bus.db, "thread", mid, "--json"]) == 0
    entry, = json.loads(capsys.readouterr().out)
    assert entry["bus_entry_id"] == "entry-1" and entry["state"] == "unconfirmed"


def test_incoming_reply_retains_ledger_reference_and_never_fakes_a_read(bus, capsys):
    assert _send(bus.db, R, "request") == 0
    capsys.readouterr()
    mid = bus.sent[0]["msg_id"]
    bus.inbox = [{"id": "remote-entry", "timestamp": cc._utcnow(),
                  "content": {"from": R, "to": A, "message": "answer", "msg_id": "response",
                              "reply_msg_id": mid}}]
    assert _pull(bus.db) == 1
    assert cc.cmd_messages(["--db", bus.db, "thread", mid, "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    assert [row["bus_entry_id"] for row in rows] == ["entry-1", "remote-entry"]
    assert all(row["state"] == "unconfirmed" for row in rows)


def test_unknown_name_still_refused(bus, capsys):
    assert _send(bus.db, "nobody-anywhere", "x") == 1
    assert "no live session" in capsys.readouterr().err
    assert bus.sent == []


def test_stale_bus_session_is_not_addressable(bus, capsys):
    assert _send(bus.db, "old", "x") == 1
    assert bus.sent == []


def _pull(db, sid=A):
    conn = cc.init_concord(db)
    try:
        return cc._bus_pull(conn, sid)
    finally:
        conn.close()


def test_oversize_never_reaches_a_local_or_shared_recipient(bus, capsys):
    for target in (B, "remote-worker", "*"):
        assert _send(bus.db, target, "a" * cc.MSG_BODY_LIMIT + " do not proceed") == 2
        assert "2000" in capsys.readouterr().err
    assert not bus.calls and not _rows(bus.db)


def test_oversize_from_older_client_is_replaced_in_full(bus):
    bus.inbox = [
        {"id": "e1", "timestamp": "2026-10-01T05:00:00Z",
         "content": {"from": R, "to": A, "message": "go" * 1000 + " only after review"}},
        {"id": "e2", "timestamp": "2026-10-01T05:00:01Z",
         "content": {"from": R, "to": A, "message": "next"}},
    ]
    assert _pull(bus.db) == 2
    bodies = {row[0]: row[3] for row in _rows(bus.db)}
    assert "omitted" in bodies["e1"] and "go" not in bodies["e1"]
    assert bodies["e2"] == "next" and _pull(bus.db) == 0


def test_pull_is_idempotent_and_advances_the_cursor(bus):
    bus.inbox = [
        {"id": "e1", "timestamp": "2026-10-01T05:00:00.123456789Z",
         "content": {"from": R, "to": A, "message": "direct", "msg_id": "m-direct",
                     "from_name": "remote-worker", "from_harness": "claude"}},
        {"id": "e2", "timestamp": "2026-10-01T05:00:01Z",
         "content": {"from": R, "to": "*", "message": "to everyone"}},
    ]
    assert _pull(bus.db) == 2
    rows = {r[0]: r for r in _rows(bus.db)}
    assert rows["m-direct"][2] == A and rows["m-direct"][4] == "claude"
    assert rows["e2"][2] == "*" and rows["e2"][4] == "bus"
    assert _pull(bus.db) == 0  # same entries again: nothing new
    since = [c for c in bus.calls if c[1] == "/chat/inbox"][-1][2]["since"][0]
    assert since == "2026-10-01T05:00:01Z"  # the server's own string, stored verbatim


def test_pull_skips_own_echo_and_mirrored_duplicates(bus):
    _send(bus.db, "local-codex", "mirrored")  # local row + bus copy with the same id
    mid = bus.sent[0]["msg_id"]
    bus.inbox = [
        {"id": "e1", "timestamp": "2026-10-01T05:00:00Z",
         "content": {"from": A, "to": B, "message": "mirrored", "msg_id": mid}},
    ]
    assert _pull(bus.db, sid=B) == 0  # B already has it locally, under the same id
    bus.inbox = [{"id": "e2", "timestamp": "2026-10-01T05:00:01Z",
                  "content": {"from": A, "to": "*", "message": "my own broadcast"}}]
    assert _pull(bus.db, sid=A) == 0  # a sender never pulls its own broadcast
    assert len(_rows(bus.db)) == 1


def test_pulled_mail_reaches_the_inbox(bus, capsys):
    bus.inbox = [{"id": "e9", "timestamp": cc._utcnow(),
                  "content": {"from": R, "to": A, "message": "read me", "msg_id": "m9",
                              "from_name": "remote-worker"}}]
    _pull(bus.db)
    cc._concord_msg_read(argparse.Namespace(db=bus.db, session=A, limit=20))
    out = capsys.readouterr().out
    assert "read me" in out and "remote-worker" in out


def test_wait_only_pulls_when_requested_and_rejects_misaddressed_mail(bus, capsys):
    args = ["--db", bus.db, "wait", "--json", "--timeout"]
    bus.inbox = [
        {"id": "e1", "timestamp": cc._utcnow(),
         "content": {"from": R, "to": B, "message": "for someone else", "msg_id": "other"}},
        {"id": "e2", "timestamp": cc._utcnow(),
         "content": {"from": R, "to": A, "message": "a private body", "msg_id": "mine"}},
    ]
    assert cc.cmd_messages([*args, "0"]) == 3
    assert not bus.calls
    capsys.readouterr()
    assert cc.cmd_messages([*args, "3", "--pull"]) == 0
    assert json.loads(capsys.readouterr().out) == {"status": "unread", "id": "mine"}
    assert [(method, path) for method, path, *_ in bus.calls] == [("GET", "/chat/inbox")]
    assert [r[0] for r in _rows(bus.db)] == ["mine"]


def test_bus_ts_normalizes_to_local_format():
    assert cc._bus_ts("2026-10-01T05:00:00.123456789Z") == "2026-10-01T05:00:00.123456Z"
    assert cc._bus_ts("2026-10-01T05:00:00Z") == "2026-10-01T05:00:00.000000Z"
    assert cc._bus_ts("2026-10-01T05:00:00.5Z") == "2026-10-01T05:00:00.500000Z"


def test_roster_lists_other_hosts_only(bus, capsys):
    cc._concord_roster(argparse.Namespace(db=bus.db, json=True))
    rows = json.loads(capsys.readouterr().out)
    remote = [r for r in rows if r.get("remote")]
    assert [r["session_id"] for r in remote] == [R]  # not A (local), not the stale one
    assert remote[0]["harness"] == "bus@hnd-fwd-gpu-01"


def test_expired_index_cannot_hide_a_live_bus_reply_address(bus, monkeypatch, capsys):
    expired = dict(LOCAL[1], liveness="none", updatedAt=cc._utc_ago(7 * 3600))
    monkeypatch.setattr(cc, "_read_registry", lambda: [LOCAL[0], expired])
    monkeypatch.setattr(cc, "_live_sessions", lambda harness=None: [LOCAL[0]])
    bus.sessions.append(dict(id=B, task="long-running", status="active", host="peer"))
    cc._concord_roster(argparse.Namespace(db=bus.db, json=True))
    rows = [r for r in json.loads(capsys.readouterr().out) if r["session_id"] == B]
    assert len(rows) == 1 and rows[0]["live"] and rows[0]["remote"]
    assert _send(bus.db, B, "review ready") == 0
    assert [entry["to"] for entry in bus.sent] == [B]
    bus.sessions[-1]["status"] = "stale"
    assert _send(bus.db, B, "must stay closed") == 1
    assert len(bus.sent) == 1


def test_scratch_db_never_reaches_the_cluster(tmp_path, monkeypatch):
    """The real guard, unpatched: any run against --db is a sandbox."""
    assert cc._bus_enabled(argparse.Namespace(db=str(tmp_path / "x.db"))) is False
    assert cc._bus_enabled(argparse.Namespace(db=None)) is True


def test_env_kill_switch(monkeypatch):
    monkeypatch.setenv("GAIUS_CONCORD_BUS", "0")
    assert cc._bus_cfg() == ("", {})


# ── concord sync: the findings half of the bus ─────────────────────────────────────────

class FakeConcord(FakeBus):
    """Adds /concord/heartbeat and /concord/finding to FakeBus."""

    def __init__(self):
        self.findings, self.new_findings, self.fail_after = [], [], None
        super().__init__()
        orig_post = self.srv.RequestHandlerClass.do_POST
        bus = self

        def do_POST(handler):
            if handler.path == "/concord/heartbeat":
                handler.rfile.read(int(handler.headers["Content-Length"]))
                return handler._json(200, {"ok": True, "new_findings": bus.new_findings})
            if handler.path == "/concord/finding":
                body = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
                if bus.fail_after is not None and len(bus.findings) >= bus.fail_after:
                    return handler._json(500, {})
                bus.findings.append(body)
                return handler._json(200, {"ok": True})
            return orig_post(handler)
        self.srv.RequestHandlerClass.do_POST = do_POST


@pytest.fixture
def concord(tmp_path, monkeypatch):
    fc = FakeConcord()
    monkeypatch.setattr(cc, "_read_registry", lambda: list(LOCAL))
    monkeypatch.setattr(cc, "_self_session", lambda: (A, 0, "ansible-02"))
    monkeypatch.setattr(cc, "_git_info", lambda cwd: ("ansible", "main"))
    monkeypatch.setattr(cc, "_bus_cfg", lambda: (fc.url, {"Content-Type": "application/json"}))
    monkeypatch.setenv("HOME", str(tmp_path))
    fc.db = str(tmp_path / "c.db")
    cc.init_concord(fc.db).close()
    yield fc
    fc.close()


def _finding(db, fid, summary, age_sec, sid=B, synced=""):
    conn = cc.init_concord(db)
    ts = cc._utc_ago(age_sec)
    conn.execute("INSERT INTO findings (id, session_id, repo, summary, files, severity, status, "
                 "reviewer, created_at, updated_at, synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (fid, sid, "ansible", summary, "[]", "info", "open", "", ts, ts, synced))
    conn.commit()
    conn.close()


def _sync(db):
    cc._concord_sync(argparse.Namespace(db=db, quiet=True, timeout=4))


def _unsynced(db):
    conn = cc.init_concord(db)
    n = conn.execute("SELECT COUNT(*) FROM findings WHERE synced_at = ''").fetchone()[0]
    conn.close()
    return n


def test_sync_pushes_recent_findings_a_few_at_a_time(concord):
    for i in range(15):
        _finding(concord.db, f"new-{i:02d}", f"recent {i:02d}", age_sec=600 - i)
    for i in range(3):
        _finding(concord.db, f"old-{i}", f"two days old {i}", age_sec=2 * 86400)
    _sync(concord.db)
    assert [f["summary"] for f in concord.findings] == [f"recent {i:02d}" for i in range(10)]
    _sync(concord.db)
    assert len(concord.findings) == 15  # the rest next run; never the old backlog
    assert _unsynced(concord.db) == 3


def test_sync_marks_each_push_as_it_lands(concord):
    """A run cut short (here: the 4th POST fails) keeps the marks for what landed, so the
    next run does not push those three again."""
    for i in range(6):
        _finding(concord.db, f"f{i}", f"finding {i}", age_sec=600 - i)
    concord.fail_after = 3
    _sync(concord.db)
    assert len(concord.findings) == 3 and _unsynced(concord.db) == 3
    concord.fail_after = None
    _sync(concord.db)
    assert [f["summary"] for f in concord.findings] == [f"finding {i}" for i in range(6)]


def test_sync_does_not_pull_back_its_own_pushes(concord):
    _finding(concord.db, "local-id", "seen it already", age_sec=60, synced=cc._utcnow())
    concord.new_findings = [
        {"id": "cluster-id", "session_id": B, "summary": "seen it already", "severity": "info"},
        {"id": "other-host", "session_id": R, "summary": "genuinely new", "severity": "info"},
    ]
    _sync(concord.db)
    conn = cc.init_concord(concord.db)
    ids = {r[0] for r in conn.execute("SELECT id FROM findings")}
    conn.close()
    assert ids == {"local-id", "other-host"}


# ── 10-02: idempotent findings (agent-orchestrator dedup) + local dedup ────────────────

U1 = "3f2504e0-4f89-41d3-9a0c-0305e82c3301"
U2 = "3f2504e0-4f89-41d3-9a0c-0305e82c3302"


def test_push_carries_the_local_id_when_it_is_a_uuid(concord):
    _finding(concord.db, U1, "has a uuid", age_sec=60)
    _finding(concord.db, "legacy-8hex", "older id shape", age_sec=59)
    _sync(concord.db)
    by_summary = {f["summary"]: f for f in concord.findings}
    assert by_summary["has a uuid"]["id"] == U1
    assert "id" not in by_summary["older id shape"]  # the cluster would 400 it


@pytest.mark.parametrize("code", [400, 409])
def test_a_refused_id_is_marked_synced_not_retried_forever(concord, code):
    orig = concord.srv.RequestHandlerClass.do_POST

    def refuse(handler):
        if handler.path == "/concord/finding":
            handler.rfile.read(int(handler.headers["Content-Length"]))
            return handler._json(code, {"ok": False})
        return orig(handler)
    concord.srv.RequestHandlerClass.do_POST = refuse
    _finding(concord.db, U1, "refused", age_sec=60)
    _sync(concord.db)
    assert _unsynced(concord.db) == 0


def test_a_5xx_still_stops_the_push_for_a_retry(concord):
    concord.fail_after = 0
    _finding(concord.db, U1, "server down", age_sec=60)
    _sync(concord.db)
    assert _unsynced(concord.db) == 1


def test_pull_skips_a_byte_cut_echo_of_a_local_finding(concord):
    """Before 10-02 the cluster cut summaries at 280 BYTES; the local copy is 280 chars."""
    text = "é" * 300
    local = text[:cc.SUMMARY_LIMIT]
    server = text.encode("utf-8")[:280].decode("utf-8", "ignore")
    assert server != local and len(server) == 140
    _finding(concord.db, U1, local, age_sec=60, synced=cc._utcnow())
    concord.new_findings = [{"id": U2, "session_id": B, "summary": server, "severity": "info"}]
    _sync(concord.db)
    conn = cc.init_concord(concord.db)
    assert [r[0] for r in conn.execute("SELECT id FROM findings")] == [U1]
    conn.close()


def _dedup(db, apply=False):
    return cc._concord_dedup(argparse.Namespace(db=db, apply=apply))


def _set(db, fid, **cols):
    conn = cc.init_concord(db)
    for k, v in cols.items():
        conn.execute(f"UPDATE findings SET {k}=? WHERE id=?", (v, fid))
    conn.commit()
    conn.close()


def _ids(db):
    conn = cc.init_concord(db)
    out = {r[0]: r[1:] for r in conn.execute("SELECT id, status, reviewer FROM findings")}
    conn.close()
    return out


def _seed_dups(db):
    _finding(db, "keep-a", "dup A", age_sec=500)
    _finding(db, "copy-a1", "dup A", age_sec=400)
    _finding(db, "copy-a2", "dup A", age_sec=300)
    _finding(db, "keep-b", "dup B", age_sec=500)
    _set(db, "keep-b", status="confirmed", reviewer="grokus")
    _finding(db, "copy-b1", "dup B", age_sec=100)
    _set(db, "copy-b1", status="stale", reviewer="claudeus")  # the 09-04 bulk sweep
    _finding(db, "keep-c", "dup C", age_sec=500)
    _finding(db, "copy-c1", "dup C", age_sec=200)
    _set(db, "copy-c1", status="refuted", reviewer="codexus")
    _finding(db, "cited-d", "dup D", age_sec=100)
    _finding(db, "keep-d", "dup D", age_sec=500)
    _finding(db, "cites", "REFUTES cited-d: it was wrong", age_sec=50)
    _finding(db, "solo", "no duplicate", age_sec=50)
    _finding(db, "other-sess", "dup A", age_sec=10, sid=R)  # same text, other author


def test_dedup_dry_run_changes_nothing(concord, capsys, tmp_path):
    _seed_dups(concord.db)
    before = open(concord.db, "rb").read()
    assert _dedup(concord.db) == 0
    out = capsys.readouterr().out
    assert "4 duplicate group(s): 4 to delete, 1 kept because cited, 1 review(s) to carry over" in out
    assert "dry run" in out
    assert open(concord.db, "rb").read() == before
    assert not list(tmp_path.glob("c.db.bak-*"))


def test_dedup_apply_keeps_oldest_cited_and_best_review(concord, tmp_path):
    _seed_dups(concord.db)
    assert _dedup(concord.db, apply=True) == 0
    got = _ids(concord.db)
    assert set(got) == {"keep-a", "keep-b", "keep-c", "keep-d", "cited-d", "cites", "solo", "other-sess"}
    assert got["keep-b"] == ("confirmed", "grokus")  # a bulk 'stale' never displaces a review
    assert got["keep-c"] == ("refuted", "codexus")   # a real review on a copy carries over
    backups = list(tmp_path.glob("c.db.bak-*"))
    assert len(backups) == 1
    import sqlite3
    b = sqlite3.connect(backups[0])
    assert b.execute("SELECT COUNT(*) FROM findings").fetchone()[0] == 12  # taken BEFORE the delete
    b.close()
    assert _dedup(concord.db, apply=True) == 0
    assert set(_ids(concord.db)) == set(got)  # a second run finds nothing


def test_dedup_groups_byte_cut_and_char_cut_copies(concord):
    text = "é" * 300
    _finding(concord.db, "char-cut", text[:cc.SUMMARY_LIMIT], age_sec=500)
    _finding(concord.db, "byte-cut", text.encode()[:280].decode("utf-8", "ignore"), age_sec=100)
    _dedup(concord.db, apply=True)
    assert set(_ids(concord.db)) == {"char-cut"}


def test_canon_matches_the_old_servers_split_character_echo():
    """Go's f.Summary[:280] could split a character; json.Marshal then sent each orphan
    byte as U+FFFD. The local 280-char copy and that echo must still compare equal."""
    local = "a" * 277 + "\U0001F534" + "bb"            # 280 chars, 283 bytes
    raw = local.encode("utf-8")[:280]                  # 'a'*277 + 3 of the 4 emoji bytes
    echo = raw.decode("utf-8", "replace")              # what Go put on the wire
    assert echo.endswith("\ufffd") and echo != local
    assert cc._finding_canon(echo) == cc._finding_canon(local)


def test_dedup_backup_sits_next_to_the_db_it_opened(concord, tmp_path, monkeypatch):
    other = tmp_path / "elsewhere"
    other.mkdir()
    db = str(other / "concord.db")
    cc.init_concord(db).close()
    _finding(db, "k", "same", age_sec=50)
    _finding(db, "c", "same", age_sec=10)
    monkeypatch.setenv("GAIUS_CONCORD_DB", db)
    assert cc._concord_dedup(argparse.Namespace(db="", apply=True)) == 0
    assert len(list(other.glob("concord.db.bak-*"))) == 1
    assert not list(tmp_path.glob("c.db.bak-*"))


def test_dedup_plans_under_the_write_lock(concord, monkeypatch):
    """A review committed after --apply starts must not be deleted: the plan is read
    inside the write transaction."""
    _finding(concord.db, "keep", "dup", age_sec=500)
    _finding(concord.db, "copy", "dup", age_sec=100)
    orig = cc._dedup_plan
    seen = {}

    def plan_inside_txn(conn):
        seen["in_txn"] = conn.in_transaction
        return orig(conn)
    monkeypatch.setattr(cc, "_dedup_plan", plan_inside_txn)
    cc._concord_dedup(argparse.Namespace(db=concord.db, apply=True))
    assert seen["in_txn"] is True


def test_pull_keeps_the_same_text_from_another_author(concord):
    """The echo check is per author: R saying what B said is R's own finding."""
    _finding(concord.db, U1, "same words", age_sec=60, synced=cc._utcnow())
    concord.new_findings = [{"id": U2, "session_id": R, "summary": "same words", "severity": "info"}]
    _sync(concord.db)
    conn = cc.init_concord(concord.db)
    got = sorted(r[0] for r in conn.execute("SELECT id FROM findings"))
    conn.close()
    assert got == sorted([U1, U2])


def test_dedup_keeps_copies_cited_outside_findings(concord):
    """A copy whose id prefix is quoted in a message, a claim note or a pool task stays."""
    _finding(concord.db, "keep-e", "dup E", age_sec=500)
    _finding(concord.db, "msgcopy1", "dup E", age_sec=400)
    _finding(concord.db, "clmcopy2", "dup E", age_sec=300)
    _finding(concord.db, "tskcopy3", "dup E", age_sec=200)
    _finding(concord.db, "freecop4", "dup E", age_sec=100)
    conn = cc.init_concord(concord.db)
    now = cc._utcnow()
    conn.execute("INSERT INTO messages (id, from_sid, to_sid, body, created_at) VALUES (?,?,?,?,?)",
                 ("m1", B, R, "see msgcopy1 for the trace", now))
    conn.execute("INSERT INTO claims (resource, session_id, note, created_at) VALUES (?,?,?,?)",
                 ("svc:x", B, "holding for clmcopy2", now))
    conn.execute("INSERT INTO pool_tasks (title, detail, created_at) VALUES (?,?,?)",
                 ("follow up", "re tskcopy3", now))
    conn.commit()
    conn.close()
    assert _dedup(concord.db, apply=True) == 0
    assert set(_ids(concord.db)) == {"keep-e", "msgcopy1", "clmcopy2", "tskcopy3"}
