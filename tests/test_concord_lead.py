"""Leads of session graphs: on the operator's word, for one graph, for a limited time."""
import contextlib
import io
import json
import threading
from datetime import timedelta

import pytest

import gaius.concord as cc
import gaius.concord_lead as cl

LIVE = [{"sessionId": f"{h}-{n}-session", "name": f"{h}-{n}", "harness": h, "status": "idle"}
        for h in ("claude", "codex", "opencode") for n in (1, 2, 3)]
SAID = ["--quote", "you lead it", "--where", "test chat"]


@pytest.fixture
def lead(tmp_path, monkeypatch):
    """Runs `gaius concord ...` against a throwaway DB; .who(sid) sets who is asking."""
    db = str(tmp_path / "c.db")
    monkeypatch.setattr(cc, "_read_registry", lambda: [dict(j) for j in LIVE])
    monkeypatch.setattr(cc, "_live_sessions", lambda harness=None: [dict(j) for j in LIVE])
    monkeypatch.setattr(cc, "_bus_enabled", lambda ns: False)
    monkeypatch.setattr(cc, "_recent_expired", lambda limit=None: [])

    def run(*args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cc.cmd_concord(["--db", db, *args]) or 0
        return rc, out.getvalue() + err.getvalue()

    def who(sid):
        monkeypatch.setattr(cl, "caller", lambda: (sid, sid.split("-")[0], not sid))

    def seats():
        return {r["name"]: r["seat"] for r in json.loads(run("roster", "--json")[1]) if r["seat"]}

    def later(**delta):
        real = cc._utcnow
        t = (cc._parse_ts(real()) + timedelta(**delta)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        monkeypatch.setattr(cc, "_utcnow", lambda: t)

    run.db, run.who, run.seats, run.later = db, who, seats, later
    who("")  # the operator's terminal
    return run


def _sql(db, *args):
    conn = cc.init_concord(db)
    rows = conn.execute(*args).fetchall()
    conn.commit()
    conn.close()
    return rows


def test_grant_seats_lead_and_workers_and_the_roster_says_so(lead):
    assert lead("lead", "grant", "docs", "claude-1", "--worker", "codex-1=author", *SAID)[0] == 0
    seats = lead.seats()
    assert seats.pop("claude-1").startswith("LEAD:docs 2d23h")
    assert seats == {"codex-1": "worker:docs"}
    out = lead("lead", "list")[1]
    assert '"you lead it" (test chat)' in out and "(author)" in out
    assert "LEAD:docs" in lead("roster")[1]


def test_handoff_keeps_the_lease_and_only_moves_to_named_successor(lead):
    assert lead("lead", "grant", "docs", "claude-1", "--successor", "codex-2",
                "--worker", "claude-2", *SAID)[0] == 0
    original = json.loads(lead("lead", "list", "--json")[1])[0]
    lead.who("claude-2-session")
    assert "codex-2" not in lead("lead", "list", "--json")[1]
    assert lead("lead", "handoff", "docs")[0] == 1
    lead.who("claude-1-session")
    lead.later(hours=26)
    assert lead("lead", "handoff", "docs")[0] == 0
    assert json.loads(lead("lead", "list", "--json")[1]) == []
    lead.who("codex-2-session")
    new = json.loads(lead("lead", "list", "--json")[1])[0]
    assert new["session"] == "codex-2-session" and not new["successor"]
    for field in ("id", "expires_at", "workers", "granted_at", "quote"):
        assert new[field] == original[field]
    assert lead("lead", "handoff", "docs")[0] == 1
    lead.later(hours=47)
    assert json.loads(lead("lead", "list", "--json")[1]) == []


def test_handoff_obeys_seat_and_harness_limits(lead, monkeypatch):
    assert lead("lead", "grant", "docs", "claude-1", "--successor", "codex-2", *SAID)[0] == 0
    assert lead("lead", "grant", "other", "codex-2", *SAID)[0] == 0
    assert lead("lead", "handoff", "docs")[0] == 1
    monkeypatch.setattr(cl, "GRAPH_HARNESSES", {"media": ("codex",)})
    assert lead("lead", "grant", "media", "codex-3", "--successor", "claude-3", *SAID)[0] == 0
    assert lead("lead", "handoff", "media")[0] == 1


def test_no_words_of_the_operator_no_lead(lead):
    with pytest.raises(SystemExit):
        lead("lead", "grant", "docs", "claude-1")
    assert lead("lead", "grant", "docs", "claude-1", "--quote", " ", "--where", "x")[0] == 1
    assert lead.seats() == {}


def test_one_lead_per_graph_and_one_graph_per_session(lead):
    assert lead("lead", "grant", "docs", "claude-1", "--worker", "claude-2", *SAID)[0] == 0
    for args in (("grant", "docs", "claude-3"), ("grant", "other", "claude-1"),
                 ("grant", "other", "claude-2"), ("seat", "docs", "claude-1")):
        assert lead("lead", *args, *SAID)[0] == 1, args


def test_a_refused_worker_undoes_the_whole_grant_and_is_recorded(lead):
    assert lead("lead", "grant", "docs", "claude-1", "--worker", "nobody", *SAID)[0] == 1
    assert lead.seats() == {}
    assert [r[0] for r in _sql(lead.db, "SELECT event FROM lead_events")] == ["refused"]


def test_a_lease_runs_out_by_itself_and_takes_its_workers_along(lead):
    lead("lead", "grant", "docs", "claude-1", "--worker", "claude-2", "--for", "30m", *SAID)
    lead.later(minutes=31)
    assert lead.seats() == {"claude-1": "LEAD expired"}
    assert lead("lead", "seat", "docs", "claude-3", *SAID)[0] == 1
    assert lead("lead", "grant", "docs", "claude-2", *SAID)[0] == 0


def test_no_lease_longer_than_a_week(lead):
    assert lead("lead", "grant", "docs", "claude-1", "--for", "8d", *SAID)[0] == 1
    assert lead("lead", "grant", "docs", "claude-1", "--for", "99999d", *SAID)[0] == 1
    assert lead("lead", "grant", "docs", "claude-1", "--for", "7d", *SAID)[0] == 0


def test_revoke_and_unseat_end_at_once(lead):
    lead("lead", "grant", "docs", "claude-1", "--worker", "claude-2", "--worker", "claude-3", *SAID)
    assert lead("lead", "unseat", "docs", "claude-2")[0] == 0
    assert "claude-2" not in lead.seats()
    assert lead("lead", "revoke", "docs")[0] == 0
    assert lead.seats() == {}


def test_an_agent_sees_only_its_own_graph(lead):
    """The roster runs inside every agent, so an unfiltered label would tell blue about red."""
    lead("lead", "grant", "docs", "claude-1", "--worker", "claude-2", "--worker", "claude-3", *SAID)
    lead("lead", "grant", "other", "codex-1", *SAID)
    lead.who("claude-1-session")
    assert set(lead.seats()) == {"claude-1", "claude-2", "claude-3"}
    lead.who("claude-2-session")
    assert set(lead.seats()) == {"claude-2"}
    out = lead("lead", "list")[1] + lead("lead", "list", "--json")[1]
    assert "claude-1" not in out and "claude-3" not in out and "other" not in out
    assert "you lead it" not in out and "test chat" not in out  # the quote can name anything
    refusal = lead("lead", "grant", "third", "codex-1", *SAID)[1]
    assert "already has a seat" in refusal and "other" not in refusal
    lead.who("opencode-3-session")
    assert lead.seats() == {}


@pytest.mark.parametrize("env", cl.AGENT_ENV)
def test_agent_variables_are_never_taken_for_the_operator(monkeypatch, env):
    for k in cl.AGENT_ENV:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(cc, "_ppid_chain", lambda *a: [0])
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("", []))
    assert cl.caller()[2] is True
    monkeypatch.setenv(env, "x")
    assert cl.caller()[2] is False


@pytest.mark.parametrize("damage", [
    "UPDATE lead_events SET data = replace(data, 'docs', 'evil') WHERE seq = 1",
    "DELETE FROM lead_events WHERE seq = 1",
    "INSERT INTO lead_events SELECT 9, at, event, data, hash FROM lead_events WHERE seq = 1",
])
def test_damaged_history_means_nobody_leads(lead, damage):
    lead("lead", "grant", "docs", "claude-1", *SAID)
    lead("lead", "grant", "other", "claude-2", *SAID)
    _sql(lead.db, damage)
    assert all(s.startswith("LEAD state error") for s in lead.seats().values())
    rc, out = lead("roster")
    assert rc == 0 and "LEAD state error" in out and "LEAD:" not in out and "claude-1" in out
    assert lead("lead", "grant", "third", "claude-3", *SAID)[0] == 4


def test_a_second_lead_written_with_a_valid_hash_is_still_an_error(lead):
    """Last row wins is the failure this design exists to prevent."""
    lead("lead", "grant", "docs", "claude-1", *SAID)
    seq, at, data, digest = _sql(lead.db, "SELECT seq, at, data, hash FROM lead_events")[0]
    data = json.dumps(dict(json.loads(data), lease_id="ld-x", session="claude-2-session"))
    _sql(lead.db, "INSERT INTO lead_events VALUES (?,?,?,?,?)",
         (seq + 1, at, "grant", data, cl._hash(digest, seq + 1, at, "grant", data)))
    assert "already has a lead" in lead("lead", "list")[1]


def test_two_grants_at_once_make_one_lead(lead):
    # Made first: two threads creating one new DB can fail on the switch to WAL, which is not under test.
    cc.init_concord(lead.db).close()
    gate, codes = threading.Barrier(2, timeout=20), []

    def grant(sid):
        conn = cc.init_concord(lead.db)
        d = {"lease_id": "ld-" + sid, "graph": "docs", "session": sid, "harness": "claude",
             "expires_at": "", "quote": "q", "where": "w"}

        def build(leases, at):
            end = cc._parse_ts(at) + timedelta(hours=1)
            return [("grant", dict(d, expires_at=end.strftime("%Y-%m-%dT%H:%M:%S.%fZ")))]
        gate.wait()
        try:
            cl.write(conn, build)
            codes.append("ok")
        except cl.Refused:
            codes.append("refused")
        conn.close()

    threads = [threading.Thread(target=grant, args=(s,)) for s in ("s-one", "s-two")]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(codes) == ["ok", "refused"]


def test_a_clock_that_steps_back_does_not_damage_the_history(lead):
    lead("lead", "grant", "docs", "claude-1", *SAID)
    lead.later(minutes=-5)
    assert lead("lead", "revoke", "docs")[0] == 0
    assert lead("lead", "list")[0] == 0


