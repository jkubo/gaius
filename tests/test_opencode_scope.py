"""Which OpenCode sessions get memory and mail, and `gaius concord msg send` to one of them.

The rule is the one of `gaius retire`: the same settings, the same mark, the same family.
"""
import argparse
import base64
import http.server
import json
import os
import re
import threading
from pathlib import Path

import pytest

from gaius import _core, concord as cc, concord_opencode as co, retire
from gaius.parsers import RetireSettingsError, _discover_opencode_sessions, opencode_left_out
from tests.test_opencode_facts import _isolate, configure, oc, run, settings  # noqa: F401  fixtures

A = "aaaa1111-claude"


def left_out(oc, sid="s1"):
    return opencode_left_out(sid, oc.path, _core.DB_PATH)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    folder = tmp_path / "lab"
    folder.mkdir()
    monkeypatch.setattr(_core, "_gaius_cfg", settings([folder]))
    return folder


def test_a_session_is_left_out_by_folder_link_mark_and_family_and_like_the_facts(oc, lab, tmp_path):
    (tmp_path / "link").symlink_to(lab)
    oc.session("in", "/work/app")
    oc.session("near", f"{lab}-notes")
    oc.session("folder", f"{lab}/run")
    oc.session("linked", f"{tmp_path}/link/run")
    oc.session("marked", meta={"gaiusBlind": True})
    oc.session("child", parent="marked")
    oc.session("fork", fork="child")
    got = {sid: left_out(oc, sid) for sid in ("in", "near", "folder", "linked", "marked", "child", "fork")}
    assert got == {"in": False, "near": False, "folder": True, "linked": True, "marked": True, "child": True, "fork": True}
    assert {p.name for p in _discover_opencode_sessions(oc.path)} == {s for s, out in got.items() if not out}


def test_a_session_the_nightly_left_out_stays_out_after_it_moved(oc, lab):
    oc.session("s1", str(lab))
    run(oc)
    oc.db.execute("UPDATE session_v2 SET directory = '/work/app'")
    assert left_out(oc)


@pytest.mark.parametrize("text", [None, "retire: [\n", "retire:\n  exclude_dirs: {}\n", "retire:\n  exclude_dir:\n    opencode: []\n",
                                  "retire:\n  exclude_dirs:\n    opencode: [{lab}/typo]\n"])
def test_settings_that_are_not_clear_let_nobody_in(oc, tmp_path, monkeypatch, capsys, text):
    oc.session("s1")
    monkeypatch.setattr(retire, "OPENCODE_DB", oc.path)
    configure(tmp_path, monkeypatch, text)
    with pytest.raises(RetireSettingsError):
        left_out(oc)
    for args in ([], ["s1"]):
        assert retire.cmd_opencode_scope(args) == 4
        said = capsys.readouterr().out
        assert said.startswith("OpenCode gets no memory and no mail: ") and said.count("\n") == 1 and "config.yaml" in said


def test_a_session_or_a_store_nobody_can_read_is_not_let_in(oc, tmp_path):
    with pytest.raises(LookupError):
        left_out(oc, "gone")
    oc.session("s1")
    _core.DB_PATH.write_text("not a database, but long enough to be read as one")
    with pytest.raises(LookupError):
        left_out(oc)
    _core.DB_PATH.unlink()
    assert not left_out(oc)
    with pytest.raises(LookupError):
        opencode_left_out("s1", tmp_path / "none.db", _core.DB_PATH)


def test_the_command_answers_with_its_exit_code(oc, lab, monkeypatch, capsys):
    monkeypatch.setattr(retire, "OPENCODE_DB", oc.path)
    oc.session("s1")
    oc.session("s2", str(lab))
    assert [retire.cmd_opencode_scope(a) for a in ([], ["s1"], ["s2"], ["s3"])] == [0, 0, 3, 4]
    assert "settings are clear, 1 folder(s) left out, 0 server(s) of others allowed" in capsys.readouterr().out
    assert _core.COMMANDS["opencode-scope"] is retire.cmd_opencode_scope


def test_servers_of_others_are_named_by_address_and_nobody_by_default(oc, tmp_path, monkeypatch, capsys):
    clear = "retire:\n  exclude_dirs:\n    opencode: []\n"
    for text, want in [("", []), ("opencode: {}\n", []), ("opencode:\n  memory_servers: []\n", []),
                       ("opencode:\n  memory_servers: ['https://api.example.com/v1', 'http://127.0.0.1:9/v1']\n",
                        ["https://api.example.com/v1", "http://127.0.0.1:9/v1"])]:
        configure(tmp_path, monkeypatch, clear + text)
        assert retire.cmd_opencode_scope(["--servers"]) == 0
        assert json.loads(capsys.readouterr().out) == want


@pytest.mark.parametrize("text", [
    "opencode: [x]\n", "opencode:\n", "opencode:\n  memory_server: []\n", "opencode:\n  memory_servers:\n",
    "opencode:\n  memory_servers: https://api.example.com\n", "opencode:\n  memory_servers: [1]\n",
    "opencode:\n  memory_servers: [api.example.com]\n", "opencode:\n  memory_servers: ['http://api.example.com/v1']\n",
    "opencode:\n  memory_servers: ['https://']\n", "opencode:\n  memory_servers: ['https://*']\n",
    "opencode:\n  memory_servers: ['https://u:p@api.example.com']\n", "opencode:\n  memory_servers: ['https://api.example.com?x']\n",
    "opencode:\n  memory_servers: ['https://api.example.com:x']\n",
    "opencode:\n  memory_servers: []\n  memory_servers: ['https://api.example.com']\n", "opencode: {}\nopencode: {}\n"])
def test_a_slip_in_the_list_of_servers_lets_nobody_in(oc, tmp_path, monkeypatch, capsys, text):
    oc.session("s1")
    monkeypatch.setattr(retire, "OPENCODE_DB", oc.path)
    configure(tmp_path, monkeypatch, "retire:\n  exclude_dirs:\n    opencode: []\n" + text)
    for args in ([], ["s1"], ["--servers"]):
        assert retire.cmd_opencode_scope(args) == 4
        said = capsys.readouterr().out
        assert "opencode" in said and said.count("\n") == 1 and "p@" not in said


# ── mail ─────────────────────────────────────────────────────────────────────────────

class Server(http.server.ThreadingHTTPServer):
    """OpenCode's background server, as far as a wake needs it."""

    def __init__(self):
        self.calls, self.active, self.status = [], {}, 200
        super().__init__(("127.0.0.1", 0), Handler)


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def answer(self, body=None):
        assert self.headers["Authorization"] == "Basic " + base64.b64encode(b"opencode:secret").decode()
        self.server.calls.append((self.command, self.path, body))
        reply = json.dumps({"data": self.server.active} if self.command == "GET" else {}).encode()
        self.send_response(200 if self.command == "GET" else self.server.status)
        self.send_header("Content-Length", str(len(reply)))
        self.end_headers()
        self.wfile.write(reply)

    do_GET = answer

    def do_POST(self):
        self.answer(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))


@pytest.fixture
def world(oc, tmp_path, monkeypatch):
    """A Claude session and the parked OpenCode session s1, a mailbox, and a server that delivers mail."""
    live = [{"sessionId": A, "name": "ansible-02", "harness": "claude", "status": "busy"},
            {"sessionId": "s1", "name": "opencode:s1", "harness": "opencode", "status": "idle"}]
    monkeypatch.setattr(cc, "_live_sessions", lambda harness=None: live)
    monkeypatch.setattr(cc, "_read_registry", lambda: live)
    monkeypatch.setattr(cc, "_self_session", lambda: (A, 0, "ansible-02"))
    monkeypatch.setattr(retire, "OPENCODE_DB", oc.path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    oc.session("s1")
    w = argparse.Namespace(oc=oc, db=str(tmp_path / "c.db"), sign=tmp_path / "opencode-mail" / str(os.getpid()),
                           note=tmp_path / "state/opencode/service.json", server=Server())
    cc.init_concord(w.db).close()
    w.sign.parent.mkdir()
    w.sign.write_text(co._started(os.getpid()))
    w.note.parent.mkdir(parents=True)
    w.service = lambda **more: w.note.write_text(json.dumps({
        "pid": os.getpid(), "url": f"http://127.0.0.1:{w.server.server_port}", "password": "secret", **more}))
    w.service()
    threading.Thread(target=w.server.serve_forever, daemon=True).start()
    w.send = lambda wake=False, body="BODY": cc._concord_msg_send(argparse.Namespace(
        db=w.db, to="s1", body=body, urgent=False, reply_to="", json=False, wake=wake))

    def sql(query):
        conn = cc.init_concord(w.db)
        try:
            return conn.execute(query).fetchall()
        finally:
            conn.close()
    w.sql = sql
    yield w
    w.server.shutdown()
    w.server.server_close()


def brief(w, capsys, boundary="tool"):
    capsys.readouterr()
    cc._concord_brief(argparse.Namespace(db=w.db, scope="inbox", session="s1", boundary=boundary))
    return capsys.readouterr().out


def test_mail_to_opencode_is_stored_and_rung_when_its_server_delivers_it(world, capsys, tmp_path):
    assert world.send() == 0
    assert "--wake starts it" in capsys.readouterr().out
    assert (tmp_path / "concord-mail/s1").exists() and world.server.calls == []
    assert "1 unread" in brief(world, capsys)


@pytest.mark.parametrize("wake", [False, True])
@pytest.mark.parametrize("case, says", [
    ("no server", "no OpenCode server that runs here delivers mail"), ("another process", "no OpenCode server"),
    ("ended", "no OpenCode server"), ("left out", "left out of agent mail on purpose"), ("settings", "get no mail now: "),
    ("unknown", "OpenCode has no session with this id")])
def test_mail_nobody_would_read_is_refused_and_not_stored(world, monkeypatch, capsys, tmp_path, case, says, wake):
    if case == "no server":
        world.sign.unlink()
    if case == "another process":           # the pid lives again, but as something else
        world.sign.write_text("1")
    if case == "ended":
        world.sign.rename(world.sign.with_name("4194305")).write_text("")
    if case == "left out":
        world.oc.db.execute("""UPDATE session_v2 SET metadata = '{"gaiusBlind": true}'""")
    if case == "settings":
        monkeypatch.setattr(_core, "_gaius_cfg", {})
    if case == "unknown":
        world.oc.db.execute("DELETE FROM session_v2")
    assert world.send(wake) == 1
    assert says in capsys.readouterr().err
    assert world.sql("SELECT COUNT(*) FROM messages") == [(0,)] and world.server.calls == []


def test_a_wake_says_that_mail_waits_and_keeps_the_notice_in_a_note(world, capsys, tmp_path):
    assert world.send(wake=True) == 0
    assert "started on it" in capsys.readouterr().out
    (_, look, _), (method, path, body) = world.server.calls
    assert (look, method, path) == ("/api/session/active", "POST", "/api/session/s1/synthetic")
    first, held = body["text"].split("\n")
    assert first == co.MAILED and re.fullmatch(r"\[gaius mail \w{32}: not sent to this model\]", held)
    note = tmp_path / "opencode-notes" / held.split()[2].rstrip(":")
    text = note.read_text()
    assert "You were started to handle this" in text and f"msg send {A}" in text and "BODY" not in text
    assert note.stat().st_mode & 0o777 == 0o600 and note.parent.stat().st_mode & 0o777 == 0o700
    assert body["metadata"] == {"source": "gaius-mail"}
    assert brief(world, capsys) == ""                       # the first step of that turn does not repeat it
    assert "1 unread" in brief(world, capsys, "stop")       # not read by the end of it: once more


def test_a_working_session_is_not_started_and_gets_the_notice_at_its_next_step(world, capsys):
    world.server.active = {"s1": {}}
    assert world.send(wake=True) == 0
    assert "already working" in capsys.readouterr().out and len(world.server.calls) == 1
    assert "1 unread" in brief(world, capsys)


@pytest.mark.parametrize("case, says", [
    ("refused", "HTTP 500"), ("no server", "did not start it"), ("not ours", "does not deliver mail"),
    ("elsewhere", "not on this machine"), ("no note", "did not start it"), ("broken note", "did not start it")])
def test_a_failed_wake_says_so_and_keeps_the_mail(world, capsys, tmp_path, case, says):
    if case == "refused":
        world.server.status = 500
    if case == "no server":
        world.service(url="http://127.0.0.1:9")
    if case == "not ours":
        world.service(pid=1)
    if case == "elsewhere":                 # the password goes to this machine only
        world.service(url=f"http://example.invalid:{world.server.server_port}")
    if case == "no note":
        world.note.unlink()
    if case == "broken note":
        world.note.write_text("[]")
    assert world.send(wake=True) == 3
    err = capsys.readouterr().err
    assert says in err and "not started" in err and "secret" not in err
    assert (tmp_path / "concord-mail/s1").exists() and "1 unread" in brief(world, capsys)
    assert [m for m, *_ in world.server.calls].count("POST") == (case == "refused")


def test_opencode_wakes_have_the_same_limit(world, capsys):
    for _ in range(cc.WAKE_MAX_PER_HOUR):
        assert world.send(wake=True) == 0
    n = len(world.server.calls)
    assert world.send(wake=True) == 3 and len(world.server.calls) == n
    assert "looping" in capsys.readouterr().err


def test_an_opencode_shell_is_its_own_session_and_never_the_one_that_started_the_server(monkeypatch):
    monkeypatch.setattr(cc, "_read_registry", lambda: [{"sessionId": A, "name": "ansible-02", "harness": "claude"}])
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("opencode", [4242]))
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", A)
    monkeypatch.setenv("CODEX_THREAD_ID", "codex")
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_1")
    assert cc._self_session()[0] == "ses_1" and cc._harness_of("ses_1") == "opencode"
    monkeypatch.delenv("OPENCODE_SESSION_ID")
    assert cc._self_session()[0].startswith("shell-")
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("claude", [1]))
    monkeypatch.delenv("CODEX_THREAD_ID")
    monkeypatch.setenv("OPENCODE_SESSION_ID", "ses_1")      # a Claude started from OpenCode's shell
    assert cc._self_session()[0] == A


def test_a_pid_alone_is_no_server(tmp_path):
    assert co._started(os.getpid()) == Path(f"/proc/{os.getpid()}/stat").read_text().rpartition(")")[2].split()[19]
    assert co._started(4194305) == "" and co._started("x") == ""
