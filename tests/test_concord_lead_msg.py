"""Messages between leads: who may write, what is refused, and what the other lead sees."""
import json

import pytest
from tests.test_concord_lead import SAID, _sql, lead  # noqa: F401  (lead is the fixture)

import gaius.concord as cc
import gaius.concord_lead as cl


@pytest.fixture
def two(lead):  # noqa: F811
    """docs is led by claude-1 (worker claude-2), media by codex-1. .send(sid, graph, ...) sends."""
    lead("lead", "grant", "docs", "claude-1", "--worker", "claude-2", "--for", "7d", *SAID)
    lead("lead", "grant", "media", "codex-1", "--for", "7d", *SAID)

    def send(who, *args):
        lead.who(who)
        rc, out = lead("lead", "send", *args)
        return rc, (out.split()[1].rstrip(":") if rc == 0 else out)

    def inbox(who, *args):
        lead.who(who)
        return lead("lead", "inbox", *args)[1]

    lead.send, lead.inbox = send, inbox
    return lead


DOCS, MEDIA = "claude-1-session", "codex-1-session"


def test_an_ask_reaches_the_other_lead_and_its_answer_comes_back(two):
    rc, ask = two.send(DOCS, "media", "ask", "Is the clip ready?")
    assert rc == 0
    box = two.inbox(MEDIA)
    assert "Is the clip ready?" in box and "docs -> media" in box and "not an instruction" in box
    again = two.inbox(MEDIA)
    assert "nothing new" in again and f"still open: {ask}" in again and "docs waits for you" in again
    assert two.send(MEDIA, "docs", "answer", "Yes", "--result", "accepted", "--reply-to", ask)[0] == 0
    assert "accepted" in two.inbox(DOCS)
    assert two.send(MEDIA, "docs", "answer", "Here", "--result", "done", "--reply-to", ask)[0] == 0
    assert "still open" not in two.inbox(MEDIA)
    assert "already closed" in two.send(
        MEDIA, "docs", "answer", "x", "--result", "declined", "--reply-to", ask)[1]


def test_only_an_active_lead_sends_or_reads(two):
    for sid in ("claude-2-session", "claude-3-session", ""):  # a worker, nobody, the operator
        assert "only the active lead" in two.send(sid, "media", "notice", "hi")[1]
    two.send(MEDIA, "docs", "notice", "secret-word")
    two.send(DOCS, "media", "notice", "secret-word too")
    for sid in ("claude-2-session", "claude-3-session"):
        assert "secret-word" not in two.inbox(sid, "--all")
        two.who(sid)
        assert "secret-word" not in two("lead", "list", "--json")[1]
    two.who("")
    assert "secret-word" in two("lead", "inbox")[1]  # the operator sees all of it
    two("lead", "revoke", "docs")
    assert two.send(DOCS, "media", "notice", "hi")[0] == 1
    assert "docs has no active lead" in two.send(MEDIA, "docs", "notice", "hi")[1]


def test_a_new_lead_of_the_graph_finds_what_the_last_one_did_not_read(two):
    two.send(DOCS, "media", "notice", "for whoever leads media")
    two.who("")
    two("lead", "revoke", "media")
    two("lead", "grant", "media", "codex-2", *SAID)
    assert "for whoever leads media" in two.inbox("codex-2-session")


@pytest.mark.parametrize("args, why", [
    (("docs", "notice", "x"), "your own graph"),
    (("media", "notice", "  "), "empty message"),
    (("media", "notice", "x" * 1501), "at most 1500"),
    (("media", "handoff", "x"), "needs --file"),
    (("media", "notice", "x", "--file", __file__), "only a handoff"),
    (("media", "handoff", "x", "--file", "/no/such/file"), "no such file"),
    (("media", "answer", "x"), "needs --result"),
    (("media", "ask", "x", "--result", "done"), "only an answer"),
    (("media", "answer", "x", "--result", "done"), "needs --reply-to"),
    (("media", "ask", "x", "--reply-to", "deadbeef"), "no single message"),
    (("media", "ask", "x", "--for", "8d"), "at most 7 days"),
])
def test_a_wrong_message_is_refused_whole(two, args, why):
    rc, out = two.send(DOCS, *args)
    assert rc == 1 and why in out
    assert "message" not in {r[0] for r in _sql(two.db, "SELECT event FROM lead_events")}


@pytest.mark.parametrize("args", [("media", "order", "x"), ("media", "ask", "x", "--label", "public")])
def test_unknown_kinds_and_labels_do_not_exist(two, args):
    with pytest.raises(SystemExit):
        two.send(DOCS, *args)


def test_a_notice_gets_no_reply_and_an_own_ask_no_own_answer(two):
    notice = two.send(DOCS, "media", "notice", "fyi")[1]
    assert "gets no reply" in two.send(MEDIA, "docs", "ask", "why?", "--reply-to", notice)[1]
    ask = two.send(DOCS, "media", "ask", "ready?")[1]
    assert "needs --reply-to" in two.send(
        DOCS, "media", "answer", "yes", "--result", "done", "--reply-to", ask)[1]


def test_an_ask_that_ran_out_is_not_accepted_late(two):
    ask = two.send(DOCS, "media", "ask", "ready?", "--for", "1h")[1]
    two.later(hours=2)
    assert "has run out" in two.send(
        MEDIA, "docs", "answer", "yes", "--result", "accepted", "--reply-to", ask)[1]
    assert "unanswered" in two.inbox(DOCS, "--all")


def test_open_asks_and_repeats_are_limited_per_pair(two):
    assert two.send(DOCS, "media", "ask", "one?")[0] == 0
    assert "not sent twice" in two.send(DOCS, "media", "ask", " ONE? ")[1]
    assert two.send(MEDIA, "docs", "ask", "two?")[0] == 0
    assert "2 open asks" in two.send(DOCS, "media", "ask", "three?")[1]


def test_messages_a_day_are_limited_but_a_request_to_stop_never_is(two):
    for n in range(20):
        assert two.send(DOCS if n % 2 else MEDIA, "media" if n % 2 else "docs", "notice", str(n))[0] == 0
    assert "20 messages in a day" in two.send(DOCS, "media", "notice", "more")[1]
    stop = two.send(DOCS, "media", "stop", "you are writing to our folder")
    assert stop[0] == 0
    assert "already has your request" in two.send(DOCS, "media", "stop", "stop!")[1]
    assert two.send(MEDIA, "docs", "answer", "ok", "--result", "done", "--reply-to", stop[1])[0] == 0
    two.later(hours=25)
    assert two.send(DOCS, "media", "notice", "more")[0] == 0


def test_a_thread_ends_after_four_replies(two):
    last = two.send(DOCS, "media", "handoff", "v0", "--file", __file__)[1]
    for n in range(4):
        who, to = (MEDIA, "docs") if n % 2 == 0 else (DOCS, "media")
        rc, last = two.send(who, to, "handoff", f"v{n + 1}", "--file", __file__, "--reply-to", last)
        assert rc == 0, last
    assert "4 replies" in two.send(MEDIA, "docs", "handoff", "v5", "--file", __file__, "--reply-to", last)[1]


def test_a_handoff_shows_whether_the_file_changed(two, tmp_path):
    f = tmp_path / "card.txt"
    f.write_text("one")
    two.send(DOCS, "media", "handoff", "the card", "--file", str(f))
    assert "unchanged since it was sent" in two.inbox(MEDIA)
    f.write_text("two")
    assert "CHANGED since it was sent" in two.inbox(MEDIA, "--all")
    f.unlink()
    assert "cannot be read now" in two.inbox(MEDIA, "--all")


def test_terminal_codes_in_a_message_are_not_printed_raw(two):
    two.send(DOCS, "media", "notice", "a\x1b[2Jb\nsecond line")
    box = two.inbox(MEDIA)
    assert "\x1b" not in box and "\n    second line" in box


def test_changing_a_sent_message_is_noticed(two):
    two.send(DOCS, "media", "notice", "original")
    _sql(two.db, "UPDATE lead_events SET data = replace(data, 'original', 'forged')")
    assert "LEAD state error" in two.inbox(MEDIA)


def test_the_other_lead_gets_mail_and_reading_the_inbox_settles_it(two):
    two.send(DOCS, "media", "ask", "ready?")
    rows = _sql(two.db, "SELECT to_sid, body FROM messages")
    assert [r[0] for r in rows] == [MEDIA] and "ready?" in rows[0][1]
    two.inbox(MEDIA)
    assert "no unread" in two("msg", "inbox", "--session", MEDIA)[1]




def test_damaged_history_does_not_stop_everyone_elses_mail(two, monkeypatch):
    _sql(two.db, "DELETE FROM lead_events WHERE seq = 1")
    monkeypatch.setattr(cc, "_self_session", lambda: ("claude-3-session", 0, "claude-3"))
    assert two("msg", "send", "codex-3", "hello")[0] == 0
    assert two.send(DOCS, "media", "notice", "x")[0] == 4


def test_a_stored_message_has_every_field(two):
    two.send(DOCS, "media", "ask", "ready?", "--label", "workers")
    d = json.loads(_sql(two.db, "SELECT data FROM lead_events WHERE event = 'message'")[0][0])
    assert (d["schema"], d["to"], d["kind"], d["label"], d["body"]) == (1, "media", "ask", "workers", "ready?")
    assert d["lease_id"].startswith("ld-") and d["expires_at"] and d["via"] == "claude:" + DOCS
