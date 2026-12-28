"""gaius deck: answers stay tied to their sources, and no weak edit gets through."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest

from gaius import _core, decks
from gaius.leitner import item_weight, qid

REPO = Path(__file__).resolve().parents[1]
GUIDE = """# Pump guide

## Retries

The pump retries a failed start three times before it raises an alarm.
Each retry waits ten seconds.

## Filters

Replace the intake filter every ninety days of running time.
"""
QUOTE = "The pump retries a failed start three times before it raises an alarm."
QUESTION = "How many times does the pump retry a failed start?"


def choices(right="Three times", wrong=("Seven times", "Eleven times", "Twenty times")):
    return [{"t": right, "ok": True, "why": "The guide says so."},
            *({"t": t, "ok": False, "why": "The guide gives another number."} for t in wrong)]


def card(q=QUESTION, **prov):
    return {"q": q, "choices": choices(), "prov": prov or {"path": "guide.md", "quote": QUOTE}}


def reader(prompt, right):
    """Answer a blind prompt the way a reader would who knows the right text."""
    for line in prompt.splitlines():
        if line[1:3] == ". " and line[3:] == right:
            return {"answer": line[0]}
    return {"answer": "none"}


class Script:
    """A model that plays back replies, and records what it was asked."""

    def __init__(self, *replies):
        self.replies, self.prompts = list(replies), []

    def ask(self, prompt):
        self.prompts.append(prompt)
        reply = self.replies.pop(0)
        return reply(prompt) if callable(reply) else reply


@pytest.fixture
def desk(tmp_path, monkeypatch):
    """A folder with a guide, a deck and an isolated home."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.delenv("GAIUS_DECK_MODEL", raising=False)
    (tmp_path / "guide.md").write_text(GUIDE)
    return tmp_path


def write(desk, *cards, **extra):
    path = desk / "deck.json"
    path.write_text(json.dumps({"cards": list(cards), **extra}))
    return path


def read(path):
    return json.loads(path.read_text())


def go(*args):
    return decks.run([str(arg) for arg in args])


def update(monkeypatch, path, *replies, args=("--apply",)):
    model = Script(*replies)
    monkeypatch.setattr(decks, "Model", lambda command: model)
    return go("update", path, "--model-cmd", "x", *args), model


# ── check ────────────────────────────────────────────────────────────────────

def test_a_current_deck_is_quiet_and_untouched(desk, capsys):
    path = write(desk, card())
    before = path.read_bytes()
    assert go("check", path) == 0
    assert "0 flagged" in capsys.readouterr().out
    assert path.read_bytes() == before


def test_each_way_a_source_can_move_has_its_own_state(desk):
    path = write(desk, card())
    assert go("update", path, "--apply") == 0
    source = decks.Sources(desk, desk / "facts.db")
    linked = read(path)["cards"][0]
    assert decks.inspect(linked, source)[0] == "ok"

    def state(text):
        (desk / "guide.md").write_text(text)
        return decks.inspect(linked, decks.Sources(desk, desk / "facts.db"))[0]

    assert state(GUIDE.replace("ninety", "sixty")) == "ok"  # another section
    assert state(GUIDE.replace("raises an alarm.", "raises\nan alarm.")) == "ok"  # rewrapped
    assert state(GUIDE.replace("ten seconds", "a minute")) == "changed"
    assert state(GUIDE.replace("three times", "five times")) == "gone"
    (desk / "guide.md").unlink()
    assert decks.inspect(linked, decks.Sources(desk, desk / "facts.db"))[0] == "missing"


def test_a_deck_cannot_reach_outside_its_root(desk):
    inner = desk / "inner"
    inner.mkdir()
    (inner / "link.md").symlink_to(desk / "guide.md")
    source = decks.Sources(inner, desk / "facts.db")
    for name in ("../guide.md", str(desk / "guide.md"), "link.md"):
        state, detail = decks.inspect(card(path=name, quote=QUOTE), source)
        assert state == "missing" and "outside" in detail


def test_check_reports_flags_shape_and_releases(desk, capsys):
    (desk / "CHANGELOG.md").write_text("# Log\n\n## 1.1.0\n\nNew.\n\n## 1.0.0\n\nOld.\n")
    broken = {**card("Which part needs a filter change?"), "choices": choices()[:3]}
    path = write(desk, card(path="guide.md", quote="A sentence that is not in there."), broken, broken,
                 watch=[{"path": "CHANGELOG.md", "seen": "1.0.0"}])
    assert go("check", path, "--json") == 1
    result = json.loads(capsys.readouterr().out)
    assert [row["state"] for row in result["flagged"]] == ["gone"]
    assert result["problems"][0] == {"id": qid(broken["q"]), "q": broken["q"],
                                     "problem": "3 choices, expected 4"}
    assert result["duplicates"] == [broken["q"]]
    assert result["releases"][0]["new"] == ["1.1.0"]


# ── facts ────────────────────────────────────────────────────────────────────

def add_fact(text, **values):
    with closing(_core.init_db()) as conn, conn:
        return conn.execute("INSERT INTO facts (fact_key, domain, fact_text, outcome) "
                            "VALUES (?, 'ops', ?, ?)",
                            (text, text, values.get("outcome"))).lastrowid


def test_a_rejected_fact_retires_its_card(desk):
    good = add_fact("The night pump is the one in the north shed.")
    bad = add_fact("The night pump is the one in the south shed.", outcome="rejected")
    path = write(desk, card("Which shed holds the night pump?", fact_ids=[good]),
                 card("Which shed held the old pump?", fact_ids=[bad]))
    before = _core.DB_PATH.read_bytes()
    assert go("update", path, "--apply") == 0
    deck = read(path)
    assert [c["q"] for c in deck["cards"]] == ["Which shed holds the night pump?"]
    assert deck["retired"][0]["retired"]["reason"] == f"fact {bad} was rejected"
    assert _core.DB_PATH.read_bytes() == before


def test_an_unknown_fact_is_held_back_not_retired(desk):
    add_fact("The night pump is the one in the north shed.")
    path = write(desk, card(fact_ids=[999]))
    assert go("update", path, "--apply") == 1
    assert len(read(path)["cards"]) == 1


# ── update ───────────────────────────────────────────────────────────────────

FIVE = "The pump retries a failed start five times before it raises an alarm."
FIXED = {"action": "rewrite", "quote": FIVE,
         "choices": choices("Five times", ("Three times", "Eleven times", "Twenty times"))}


def moved(desk):
    (desk / "guide.md").write_text(GUIDE.replace("three times", "five times"))
    return write(desk, {**card(), "topic": "retries", "note": "mine"})


def test_without_a_model_nothing_is_guessed(desk, capsys):
    path = moved(desk)
    before = path.read_bytes()
    assert go("update", path, "--apply") == 1
    assert path.read_bytes() == before
    assert "--model-cmd" in capsys.readouterr().out


def test_a_repair_changes_the_answer_and_never_the_question(desk, monkeypatch):
    path = moved(desk)
    reply = {**FIXED, "q": "A question the model made up?"}
    code, model = update(monkeypatch, path, reply, lambda p: reader(p, "Five times"))
    assert code == 0
    fixed = read(path)["cards"][0]
    assert fixed["q"] == QUESTION and fixed["topic"] == "retries" and fixed["note"] == "mine"
    assert next(c["t"] for c in fixed["choices"] if c["ok"]) == "Five times"
    assert go("check", path) == 0
    assert "ok" not in model.prompts[1].split("Question:")[1].split("Everything")[0].split()


def test_a_dry_run_shows_the_change_and_writes_nothing(desk, monkeypatch, capsys):
    path = moved(desk)
    before = path.read_bytes()
    code, _ = update(monkeypatch, path, FIXED, lambda p: reader(p, "Five times"), args=())
    out = capsys.readouterr().out
    assert code == 0 and path.read_bytes() == before
    assert "was: Three times" in out and "now: Five times" in out and "Nothing was written" in out


@pytest.mark.parametrize("reply, blind, reason", [
    ({**FIXED, "quote": "The pump retries exactly five times and then it stops."}, None, "quote"),
    ({**FIXED, "choices": FIXED["choices"][:3]}, None, "3 choices"),
    ({**FIXED, "choices": choices("Five times", ("Three times", "Three times", "Ten times"))},
     None, "same text"),
    (FIXED, {"answer": "none"}, "only the source"),
    (FIXED, None, "only the source"),
    ({"action": "keep", "quote": FIVE}, lambda p: reader(p, "Five times"), "only the source"),
    (None, None, "one JSON object"),
])
def test_a_weak_repair_is_refused_and_the_card_stays_flagged(desk, monkeypatch, capsys,
                                                              reply, blind, reason):
    path = moved(desk)
    before = path.read_bytes()
    asks_blind = reason == "only the source"
    code, model = update(monkeypatch, path, *([reply, blind] if asks_blind else [reply]) * decks.TRIES)
    assert code == 1 and path.read_bytes() == before
    assert reason in capsys.readouterr().out
    assert "refused" in model.prompts[-2 if asks_blind else -1]
    assert not model.replies


@pytest.mark.parametrize("blind, retired", [
    ({"answer": "none"}, True), (lambda p: reader(p, "Three times"), False), (None, False)])
def test_retiring_needs_a_reader_who_finds_no_answer(desk, monkeypatch, blind, retired):
    path = moved(desk)
    drop = {"action": "retire", "reason": "The guide no longer covers retries."}
    code, _ = update(monkeypatch, path, *[drop, blind] * (1 if retired else decks.TRIES))
    deck = read(path)
    assert (code == 0) is retired
    assert (len(deck["cards"]), len(deck["retired"]) if retired else 0) == ((0, 1) if retired else (1, 0))


@pytest.mark.parametrize("where", ["source", "card", "release"])
def test_text_with_a_credential_is_never_sent(desk, monkeypatch, where):
    path = moved(desk)
    leak = "ghp_" + "A1b2C3d4" * 5
    if where == "source":
        text = GUIDE.replace("three times", "five times")
        (desk / "guide.md").write_text(f"{text}\nToken {leak}\n")
    elif where == "card":
        path = write(desk, card(f"Who may use the token {leak}?"))
    else:
        (desk / "guide.md").write_text(GUIDE)
        (desk / "CHANGELOG.md").write_text(f"## 1.1.0\n\nToken {leak}\n\n## 1.0.0\n")
        path = write(desk, watch=[{"path": "CHANGELOG.md", "seen": "1.0.0"}])
    code, model = update(monkeypatch, path)
    assert code == 1 and model.prompts == []


def test_an_edit_made_during_the_run_wins(desk, monkeypatch, capsys):
    path = moved(desk)

    def meddle(prompt):
        path.write_text(json.dumps({"cards": [], "name": "edited by hand"}))
        return reader(prompt, "Five times")

    code, _ = update(monkeypatch, path, FIXED, meddle)
    assert code == 1 and read(path)["name"] == "edited by hand"
    assert "changed on disk" in capsys.readouterr().out


def test_keep_clears_only_a_flag_a_reader_can_judge(desk):
    path = write(desk, card())
    go("update", path, "--apply")
    (desk / "guide.md").write_text(GUIDE.replace("ten seconds", "a minute"))
    assert go("check", path) == 1
    assert go("keep", path, qid(QUESTION)) == 0
    assert go("check", path) == 0
    (desk / "guide.md").write_text(GUIDE.replace("three times", "five times"))
    with pytest.raises(SystemExit):
        go("keep", path, qid(QUESTION))


# ── changelog ────────────────────────────────────────────────────────────────

LOG = """# Changelog

## [1.3.0] (unreleased)

### Python 3.12 support

Not out yet.

## [1.2.0] - 2026-11-02

```
## 9.9.9 is an example, not a release
```

The pump now sends one alarm by text message when it stops.

## [1.1.0] - 2026-10-01

The pump writes every start to a log file on the memory card.

## [1.0.0] - 2026-09-01

First release.
"""
ALARM = "The pump now sends one alarm by text message when it stops."


def news(q="How does the pump tell you that it stopped?", quote=ALARM):
    return {"cards": [{"q": q, "quote": quote, "choices": choices(
        "By text message", ("By a phone call", "By a red light", "By an email note"))}]}


def test_releases_ignore_code_unreleased_and_deeper_headings():
    found = decks.releases(LOG)
    assert [name for name, _ in found] == ["1.2.0", "1.1.0", "1.0.0"]
    assert ALARM in found[0][1] and "memory card" not in found[0][1]
    assert [n for n, _ in decks.releases("# 2.0 guide\n## 2026-01-02\na\n## 2026-01-01\nb\n")] == [
        "2026-01-02", "2026-01-01"]
    underlined = decks.releases("Log\n===\n\n1.1.0 / 2026-01-02\n---\n * a\n\n1.0.0\n---\n * b\n")
    assert [n for n, _ in underlined] == ["1.1.0", "1.0.0"] and "* b" not in underlined[0][1]


def test_a_new_deck_starts_at_the_newest_release(desk):
    (desk / "CHANGELOG.md").write_text(LOG)
    path = write(desk, watch=[{"path": "CHANGELOG.md"}])
    assert go("update", path, "--apply") == 0
    assert read(path)["watch"][0]["seen"] == "1.2.0" and read(path)["cards"] == []


def test_new_releases_become_cards_oldest_first(desk, monkeypatch):
    (desk / "CHANGELOG.md").write_text(LOG)
    path = write(desk, watch=[{"path": "CHANGELOG.md", "seen": "1.0.0"}])
    code, model = update(monkeypatch, path, {"cards": []}, news(),
                         lambda p: reader(p, "By text message"))
    deck = read(path)
    assert code == 0 and deck["watch"][0]["seen"] == "1.2.0"
    assert "1.1.0" in model.prompts[0] and "1.2.0" in model.prompts[1]
    assert deck["cards"][0]["topic"] == "1.2.0" and go("check", path) == 0


def test_a_refused_question_is_tried_again_and_then_counted(desk, monkeypatch, capsys):
    (desk / "CHANGELOG.md").write_text(LOG)
    path = write(desk, watch=[{"path": "CHANGELOG.md", "seen": "1.1.0"}])
    bad = news("Where does the pump send its alarm?", "Nothing in the log says this.")["cards"]
    code, model = update(monkeypatch, path, {"cards": news()["cards"] + bad},
                         lambda p: reader(p, "By text message"), {"cards": bad}, {"cards": bad})
    assert code == 0 and len(read(path)["cards"]) == 1 and not model.replies
    assert "do not repeat" in model.prompts[-1] and "refused" in model.prompts[-1]
    assert "1 new, 1 refused" in capsys.readouterr().out


def test_an_unhandled_release_is_tried_again_next_time(desk, monkeypatch, capsys):
    (desk / "CHANGELOG.md").write_text(LOG)
    path = write(desk, watch=[{"path": "CHANGELOG.md", "seen": "1.1.0"}])
    code, _ = update(monkeypatch, path, *[news(quote="Nothing in the log says this.")] * decks.TRIES)
    assert code == 1 and read(path)["watch"][0]["seen"] == "1.1.0"
    (desk / "CHANGELOG.md").write_text(LOG.replace("1.1.0", "1.1.1"))
    capsys.readouterr()
    assert go("check", path) == 1
    assert "no longer lists 1.1.0" in capsys.readouterr().out


def test_a_retired_question_does_not_come_back(desk, monkeypatch):
    (desk / "CHANGELOG.md").write_text(LOG)
    path = write(desk, retired=[{"q": news()["cards"][0]["q"]}],
                 watch=[{"path": "CHANGELOG.md", "seen": "1.1.0"}])
    code, _ = update(monkeypatch, path, *[news()] * decks.TRIES)
    assert code == 1 and read(path)["cards"] == []


# ── study ────────────────────────────────────────────────────────────────────

@pytest.fixture
def person(monkeypatch):
    from gaius.review import _AGENT_ENV
    for name in _AGENT_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(decks.random, "shuffle", lambda rows: None)

    def answers(*typed):
        queue = list(typed)
        monkeypatch.setattr("builtins.input", lambda prompt="": queue.pop(0))
    return answers


def progress():
    with closing(sqlite3.connect(Path.home() / ".gaius" / "decks.sqlite3")) as conn:
        return {row[0]: row[1:] for row in conn.execute("SELECT * FROM progress")}


def test_study_grades_and_shows_the_source(desk, person, capsys):
    path = write(desk, card())
    person("x", "a")
    assert go("study", path) == 0
    out = capsys.readouterr().out
    assert "Right." in out and QUOTE in out
    assert progress()[qid(QUESTION)][:4] == (1, 1, 1, 0)
    person("b")
    go("study", path)
    assert progress()[qid(QUESTION)][:4] == (0, 2, 1, 1)


def test_study_never_asks_a_card_whose_source_is_gone(desk, person, capsys):
    path = moved(desk)
    person()
    assert go("study", path) == 0
    out = capsys.readouterr().out
    assert "1 card held back" in out and QUESTION not in out


def test_a_changed_answer_comes_back_like_a_miss():
    rec = {"b": 5, "n": 6, "c": 6, "w": 0, "answer": decks._answer_key(card())}
    assert decks._urgency(card(), rec) == 1.0
    changed = {**card(), "choices": choices("Five times")}
    assert item_weight(rec, decks._urgency(changed, rec)) == decks.BOX_WEIGHT[0]


def test_agents_can_read_the_report_but_not_study(desk, person, monkeypatch, capsys):
    path = write(desk, card())
    monkeypatch.setenv("CLAUDECODE", "1")
    person("a")
    with pytest.raises(SystemExit):
        go("study", path)
    assert "needs a person" in capsys.readouterr().err
    assert go("study", path, "--report") == 0
    assert "1 unseen" in capsys.readouterr().out


# ── the command itself ───────────────────────────────────────────────────────

def test_the_real_command_runs_a_model_in_an_empty_folder(desk):
    path = moved(desk)
    tool = desk / "model.py"
    tool.write_text(
        "import json, os, sys\n"
        "prompt = sys.stdin.read()\n"
        "assert os.listdir('.') == []\n"
        f"fixed = {FIXED!r}\n"
        "if 'Answer a multiple-choice' in prompt:\n"
        "    line = next(l for l in prompt.splitlines() if l[1:] == '. Five times')\n"
        "    fixed = {'answer': line[0]}\n"
        "print('Here you go:\\n' + json.dumps(fixed))\n")
    env = {"PATH": os.environ["PATH"], "HOME": str(desk / "home"), "PYTHONPATH": str(REPO),
           "GAIUS_CONFIG": "/dev/null", "GAIUS_DECK_MODEL": f"{sys.executable} {tool}"}

    def cli(*args):
        return subprocess.run([sys.executable, "-m", "gaius", "deck", *args, str(path)],
                              capture_output=True, text=True, env=env, timeout=60)

    assert cli("check").returncode == 1
    done = cli("update", "--apply")
    assert done.returncode == 0, done.stdout + done.stderr
    assert "now: Five times" in done.stdout
    assert cli("check").returncode == 0
    env["GAIUS_DECK_MODEL"] = "/no/such/model"
    (desk / "guide.md").write_text(GUIDE)
    stopped = cli("update", "--apply")
    assert stopped.returncode == 1 and "Cannot run" in stopped.stdout
    assert not (desk / "home" / ".gaius" / "facts.db").exists()


def test_a_timeout_also_stops_what_a_wrapper_script_started(desk, monkeypatch):
    monkeypatch.setattr(decks, "MODEL_SECONDS", 1)
    script = desk / "wrapper.sh"
    script.write_text(f"#!/bin/sh\n(for i in $(seq 100); do echo x >> {desk}/beat; sleep 0.1; done) &\nwait\n")
    script.chmod(0o755)
    with pytest.raises(decks.DeckError, match="ran past"):
        decks.Model(str(script)).ask("hello")
    beats = (desk / "beat").stat().st_size
    time.sleep(0.6)
    assert beats and (desk / "beat").stat().st_size == beats


def test_a_failing_model_says_why(desk):
    with pytest.raises(decks.DeckError, match="exit code 3. Not logged in"):
        decks.Model("sh -c 'echo starting >&2; echo Not logged in >&2; exit 3'").ask("hello")


def test_bad_input_is_a_short_message_not_a_traceback(desk, capsys):
    for text in ("[]", "{", '{"cards": [1]}', '{"cards": [{"q": "x"}]}',
                 '{"cards": [{"q": "x", "choices": [], "prov": null}]}'):
        path = desk / "bad.json"
        path.write_text(text)
        with pytest.raises(SystemExit) as stop:
            go("check", path)
        assert stop.value.code == 2
        assert "Traceback" not in capsys.readouterr().err


def test_the_starter_deck_still_matches_the_docs(capsys):
    """Editing a sentence the starter deck quotes fails here, not in front of a reader."""
    starter = REPO / "examples" / "decks" / "gaius.json"
    if not starter.exists():
        pytest.skip("examples are not part of this tree")
    source = decks.Sources(REPO, REPO / "none.db")
    deck, _ = decks.load(starter)
    assert len(deck["cards"]) >= 10
    survey = decks._survey(deck, source)
    assert survey["flagged"] == survey["problems"] == survey["duplicates"] == []
    assert survey["unbound"] == 0 and not survey["releases"][0]["error"]
