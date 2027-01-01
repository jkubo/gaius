"""Facts from OpenCode, the time of a Grok fact, and folders that give no facts.

Run:
    pytest tests/test_opencode_facts.py -v
"""
import json
import os
import re
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote

import pytest

os.environ["GAIUS_CONFIG"] = "/dev/null"
sys.path.insert(0, str(Path(__file__).parent.parent))

import gaius._core as _core  # noqa: E402
from gaius import parsers, retire  # noqa: E402
from gaius.parsers import (  # noqa: E402
    RetireSettingsError, _discover_codex_sessions, _discover_grok_sessions, _discover_opencode_sessions,
    parse_codex_events, parse_grok_events, parse_opencode_events,
)

ANSWER = "The queue retries five times and then parks the message in the dead letter table."
OTHER = "Backups run every night at two and are kept for thirty days on the second disk."
T0 = 1_790_000_000_000
FIRST = "2026-09-21T14:13:21+00:00"     # T0 and one second: the time of the first message


def settings(opencode=(), grok=(), models=()):
    return {"retire": {"exclude_dirs": {"opencode": [str(d) for d in opencode], "grok": [str(d) for d in grok]},
                       "exclude_models": list(models)}}


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(_core, "STAGING_DIR", tmp_path / "staged")
    monkeypatch.setattr(_core, "_gaius_cfg", settings())
    monkeypatch.setattr(_core, "_gaius_cfg_error", "")


class OpenCode:
    """A small OpenCode database: only the columns the reader names."""

    def __init__(self, path):
        self.path, self.n = path, 0
        self.db = sqlite3.connect(path, isolation_level=None)
        self.db.executescript("""
            CREATE TABLE session_v2 (id TEXT, parent_id TEXT, fork_session_id TEXT, directory TEXT,
                                     metadata TEXT, time_created INTEGER);
            CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, seq INTEGER,
                                          time_created INTEGER, data TEXT);
            CREATE TABLE session_part (message_id TEXT, session_id TEXT, ordinal INTEGER, type TEXT,
                                       data TEXT);""")

    def session(self, sid, folder="/work/app", parent=None, fork=None, meta=None, created=T0):
        self.db.execute("INSERT INTO session_v2 VALUES (?,?,?,?,?,?)",
                        (sid, parent, fork, folder, json.dumps(meta) if meta else None, created))

    def message(self, sid, kind, data):
        self.n += 1
        self.db.execute("INSERT INTO session_message VALUES (?,?,?,?,?,?)",
                        (f"m{self.n}", sid, kind, self.n, T0 + self.n * 1000, json.dumps(data)))
        return f"m{self.n}"

    def ask(self, sid, text, **more):
        self.message(sid, "user", dict(text=text, **more))

    def answer(self, sid, *texts, tool=False, model="qwen/qwen3-coder", **more):
        data = dict(model={"id": model, "providerID": "x"}, time={"completed": T0}, finish="stop")
        mid = self.message(sid, "assistant", {**data, **more})
        parts = [("text", {"text": t}) for t in texts] + ([("tool", {})] if tool else [])
        for i, (kind, part) in enumerate(parts):
            self.db.execute("INSERT INTO session_part VALUES (?,?,?,?,?)",
                            (mid, sid, i, kind, json.dumps(part)))


@pytest.fixture
def oc(tmp_path):
    return OpenCode(tmp_path / "opencode.db")


def parse(oc, sid="s1"):
    return parse_opencode_events(oc.path / sid)


def run(oc):
    conn = _core.init_db(_core.DB_PATH)
    retire._retire_event_sessions(oc.path, parse_opencode_events, "opencode-facts", "opencode", conn,
                                  discover_fn=_discover_opencode_sessions, reread=True)
    return conn


# ── what an answer is ─────────────────────────────────────────────────────────

def test_an_answer_becomes_one_event_with_the_time_of_its_prompt(oc):
    oc.session("s1")
    oc.ask("s1", "How often does the queue retry?")
    oc.answer("s1", ANSWER, OTHER)
    [e] = parse(oc)
    assert (e["agent"], e["session_uuid"], e["type"]) == ("opencode", "s1", "decision")
    assert e["subject"] == "How often does the queue retry?"
    assert e["description"] == f"{ANSWER}\n{OTHER}"
    assert e["said_at"] == e["timestamp"] == FIRST
    assert (e["model_family"], e["model_version"]) == ("qwen", "qwen/qwen3-coder")


@pytest.mark.parametrize("how", [
    dict(tool=True), dict(error={"type": "aborted"}), dict(time={}),
])
def test_narration_errors_and_unfinished_answers_are_no_facts(oc, how):
    oc.session("s1")
    oc.ask("s1", "How often does the queue retry?")
    oc.answer("s1", ANSWER, **how)
    assert parse(oc) == []


@pytest.mark.parametrize("text", [
    "The answer is five.",
    "Here it is, as asked: FORGEJO_TOKEN=abcdef and some more text",
    "Here it is, as asked: ghp_" + "a1B2" * 9 + " and some more text",
    "Let me check the queue settings first and then look at the logs.",
])
def test_short_secret_and_boilerplate_text_is_no_fact(oc, text):
    oc.session("s1")
    oc.ask("s1", "How often does the queue retry?")
    oc.answer("s1", text)
    assert parse(oc) == []


def test_a_long_answer_that_opens_like_boilerplate_is_kept(oc):
    oc.session("s1")
    oc.answer("s1", "Done. " + ANSWER)
    assert parse(oc) == []
    oc.answer("s1", f"Done. {ANSWER} {OTHER}")
    assert len(parse(oc)) == 1


def test_a_secret_in_the_prompt_is_not_kept_as_the_subject(oc):
    oc.session("s1")
    oc.ask("s1", "use ghp_" + "a1B2" * 9)
    oc.answer("s1", ANSWER)
    assert parse(oc)[0]["subject"] == "(no preceding user query)"


def test_a_prompt_from_another_agent_is_never_the_subject(oc):
    oc.session("s1")
    oc.ask("s1", "Written by an agent", metadata={"sessionOrigin": "s0"})
    oc.answer("s1", ANSWER)
    oc.session("s2", parent="s1")
    oc.ask("s2", "Written by the parent")
    oc.answer("s2", OTHER)
    assert {parse(oc, s)[0]["subject"] for s in ("s1", "s2")} == {"(no preceding user query)"}


def test_a_fork_gives_only_its_own_answers(oc):
    oc.session("s1", fork="s0", created=T0 + 2500)
    oc.ask("s1", "copied prompt")
    oc.answer("s1", ANSWER)
    oc.ask("s1", "own prompt")
    oc.answer("s1", OTHER)
    assert [e["subject"] for e in parse(oc)] == ["own prompt"]


def test_an_answer_the_user_undid_is_no_fact(oc):
    """OpenCode keeps undone messages until the next prompt."""
    oc.session("s1")
    oc.ask("s1", "one")
    oc.answer("s1", ANSWER)
    oc.ask("s1", "two")
    oc.answer("s1", OTHER)
    oc.db.execute("ALTER TABLE session_v2 ADD COLUMN revert TEXT")
    assert len(parse(oc)) == 2
    oc.db.execute("""UPDATE session_v2 SET revert = '{"messageID": "m3"}'""")
    assert [e["description"] for e in parse(oc)] == [ANSWER]
    oc.db.execute("UPDATE session_v2 SET revert = 'damaged'")
    assert len(parse(oc)) == 2


def test_a_long_answer_is_cut_and_searched_for_a_secret_to_its_end(oc):
    oc.session("s1")
    oc.answer("s1", ANSWER + " x" * 2000)
    oc.answer("s1", ANSWER + " x" * 2000 + " password: " + "x7Kp2Qw9" + "Zr4")
    [event] = parse(oc)
    assert len(event["description"]) == 2000


def test_the_database_is_opened_read_only_and_read_at_one_moment(oc, monkeypatch):
    oc.session("s1")
    oc.answer("s1", ANSWER)
    with parsers._opencode_db(oc.path) as db, pytest.raises(sqlite3.OperationalError, match="readonly"):
        db.execute("DELETE FROM session_v2")
    oc.db.execute("PRAGMA journal_mode = WAL")
    real = parsers._opencode_db

    class Meanwhile:
        """Another program deletes the parts after the messages were read."""

        def __init__(self, path):
            self.context = real(path)

        def __enter__(self):
            self.db = self.context.__enter__()
            return self

        def __exit__(self, *error):
            return self.context.__exit__(*error)

        def execute(self, sql, *args):
            if "session_part" in sql:
                oc.db.execute("DELETE FROM session_part")
            return self.db.execute(sql, *args)
    monkeypatch.setattr(parsers, "_opencode_db", Meanwhile)
    assert len(parse(oc)) == 1


def test_a_damaged_message_costs_only_itself(oc, capsys):
    oc.session("s1")
    oc.ask("s1", "first prompt")
    oc.message("s1", "user", ["not", "an", "object"])
    oc.answer("s1", ANSWER)
    oc.answer("s1", OTHER, model=None)
    [e] = parse(oc)
    assert (e["subject"], e["said_at"]) == ("(no preceding user query)", None)
    assert capsys.readouterr().err.count("damaged message") == 2


@pytest.mark.parametrize("model, family", [
    ("qwen4-abl", "qwen"), ("org/deepseek-v4.1-free", "deepseek"), ("gpt-6.1", "codex"),
    ("anthropic.claude-sonnet-5", "claude"), ("7b", "opencode"),
])
def test_the_family_is_the_model_not_the_provider(oc, model, family):
    oc.session("s1")
    oc.answer("s1", ANSWER, model=model)
    assert parse(oc)[0]["model_family"] == family


# ── storing ───────────────────────────────────────────────────────────────────

def test_retire_stores_the_fact_and_a_second_run_changes_nothing(oc):
    oc.session("s1")
    oc.ask("s1", "How often does the queue retry?")
    oc.answer("s1", ANSWER)
    conn = run(oc)
    row = conn.execute("SELECT fact_text, source, source_agent, said_at, sessions FROM facts").fetchall()
    assert [tuple(r) for r in row] == [(ANSWER, "opencode", "opencode", FIRST, '["s1"]')]
    assert [tuple(r) for r in conn.execute("SELECT uuid, agent FROM sessions")] == [("s1", "opencode")]

    def state(c):
        return [tuple(r) for t in ("facts", "sessions") for r in c.execute(f"SELECT * FROM {t}")]
    before, staged = state(conn), (_core.STAGING_DIR / "opencode-facts/s1.jsonl").read_bytes()
    assert state(run(oc)) == before
    assert (_core.STAGING_DIR / "opencode-facts/s1.jsonl").read_bytes() == staged


def test_a_grown_session_adds_the_new_answer_and_brings_nothing_back(oc):
    oc.session("s1")
    oc.ask("s1", "How often does the queue retry?")
    oc.answer("s1", ANSWER)
    conn = run(oc)
    conn.execute("UPDATE facts SET tombstoned_at = 'now', tombstone_reason = 'wrong'")
    conn.commit()
    staged = _core.STAGING_DIR / "opencode-facts" / "s1.jsonl"
    oc.ask("s1", "When do backups run?")
    oc.answer("s1", OTHER)
    conn = run(oc)
    assert [r[0] for r in conn.execute("SELECT fact_text FROM facts WHERE tombstoned_at IS NULL")] == [OTHER]
    assert len(staged.read_text().splitlines()) == 2
    staged.unlink()                     # the facts alone must be enough to know it
    oc.answer("s1", "A third answer, long enough to be kept as a fact of its own.")
    conn = run(oc)
    assert conn.execute("SELECT count(*) FROM facts WHERE fact_text = ?", (ANSWER,)).fetchone()[0] == 1


def test_an_answer_merged_into_a_similar_fact_is_not_offered_again(oc):
    """Its key is in the staged file only, because the store kept the older fact."""
    oc.session("s1")
    oc.answer("s1", ANSWER)
    conn = run(oc)
    conn.execute("UPDATE facts SET fact_key = 'another'")
    conn.commit()
    run(oc)
    assert conn.execute("SELECT count(*) FROM facts").fetchone()[0] == 1
    assert len((_core.STAGING_DIR / "opencode-facts/s1.jsonl").read_text().splitlines()) == 1


def test_a_session_without_an_answer_is_not_registered(oc):
    oc.session("s1")
    oc.answer("s1", ANSWER, tool=True)
    assert run(oc).execute("SELECT count(*) FROM sessions").fetchone()[0] == 0


def test_plain_retire_sweeps_opencode(oc, tmp_path, monkeypatch):
    oc.session("s1")
    oc.answer("s1", ANSWER)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "nobody")
    monkeypatch.setattr(_core, "PROJECT_DIR", tmp_path / "none")
    monkeypatch.setattr(_core, "EXTRA_SESSIONS_DIR", None)
    monkeypatch.setattr(retire, "OPENCODE_DB", oc.path)
    retire.cmd_retire([])
    conn = _core.init_db(_core.DB_PATH)
    assert conn.execute("SELECT count(*) FROM facts WHERE source = 'opencode'").fetchone()[0] == 1


def test_a_database_that_cannot_be_read_is_reported_not_raised(tmp_path, capsys):
    bad = tmp_path / "opencode.db"
    bad.write_text("not a database, just text that is long enough to be looked at")
    assert list(_discover_opencode_sessions(bad)) == []
    assert parse_opencode_events(bad / "s1") == []
    assert capsys.readouterr().err.count("failed to read") == 2


# ── folders that give no facts ────────────────────────────────────────────────

def test_nothing_is_left_out_by_default(oc):
    oc.session("s1", folder="/work/lab")
    assert [p.name for p in _discover_opencode_sessions(oc.path)] == ["s1"]


def test_opencode_sessions_of_an_excluded_folder_and_their_children_are_left_out(oc, tmp_path, monkeypatch):
    lab, link = tmp_path / "lab", tmp_path / "link"
    lab.mkdir()
    link.symlink_to(lab)
    monkeypatch.setattr(_core, "_gaius_cfg", settings([lab]))
    dashed = re.sub(r"[^A-Za-z0-9]", "-", str(lab))
    oc.session("itself", folder=str(lab))
    oc.session("below", folder=f"{lab}/a/b")
    oc.session("link", folder=str(link))
    oc.session("scratch", folder=f"/tmp/claude-1000/{dashed}/x/scratchpad")
    oc.session("child", folder="/work/app", parent="below")
    oc.session("grandchild", folder="/work/app", parent="child")
    oc.session("marked", folder="/work/app", meta={"gaiusBlind": True})
    oc.session("near", folder=f"{lab}oratory")
    oc.session("other", folder=f"/work{lab}")
    assert {p.name for p in _discover_opencode_sessions(oc.path)} == {"near", "other"}


def test_the_folder_is_named_per_agent(oc, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "is_dir", lambda p, real=Path.is_dir: str(p) == "/work/lab" or real(p))
    monkeypatch.setattr(_core, "_gaius_cfg", settings(grok=["/work/lab"]))
    root = tmp_path / "sessions"
    for sid, cwd, info in (("by-name", "%2Fwork%2Flab%2Fx", None), ("by-summary", "%2Felsewhere", "/work/lab"),
                           ("kept", "%2Fwork%2Fapp", "/work/app")):
        folder = root / cwd / sid
        folder.mkdir(parents=True)
        (folder / "chat_history.jsonl").write_text("{}\n")
        if info:
            (folder / "summary.json").write_text(json.dumps({"info": {"cwd": info}}))
    assert [p.name for p in _discover_grok_sessions(root)] == ["kept"]
    lab = tmp_path / "lab"
    lab.mkdir()
    monkeypatch.setattr(_core, "_gaius_cfg", settings(grok=[lab]))
    oc.session("s1", folder=str(lab))
    assert [p.name for p in _discover_opencode_sessions(oc.path)] == ["s1"]


CONFIG = """
retire:
  exclude_dirs:
    opencode: [{lab}]
    grok: [{lab}]
  exclude_models: [weak]
"""
SLIPS = {
    "no file": (lambda t: None, "exclude_dirs.opencode is missing"),
    "a syntax error in another line": (lambda t: t + "other: [1, 2\n", "cannot be read as YAML"),
    "a tab in another line": (lambda t: t + "x:\n\ty: 1\n", "cannot be read as YAML (line "),
    "a second retire": (lambda t: "retire:\n  exclude_models: [other]\n" + t, "more than one retire"),
    "two lists of folders": (lambda t: t.replace("  exclude_models", "  exclude_dirs: {opencode: []}\n  exclude_models"),
                             "more than one retire.exclude_dirs: key"),
    "two lists of OpenCode": (lambda t: t.replace("    grok", "    opencode: []\n    grok"),
                              "more than one retire.exclude_dirs.opencode: key"),
    "two lists of Grok": (lambda t: t.replace("  exclude_models", "    'grok': []\n  exclude_models"),
                          "more than one retire.exclude_dirs.grok: key"),
    "two lists of models": (lambda t: t + "  exclude_models: []\n", "more than one retire.exclude_models: key"),
    "opencode is not named": (lambda t: t.replace("    opencode: [{lab}]\n", ""), "exclude_dirs.opencode is missing"),
    "no value": (lambda t: t.replace("opencode: [{lab}]", "opencode:"), "exclude_dirs.opencode must be a list"),
    "retire has no value": (lambda t: "retire:\n", "retire must have keys"),
    "the key misspelled": (lambda t: t.replace("exclude_dirs", "exclude_dir"), "retire.exclude_dir is not a setting"),
    "the models misspelled": (lambda t: t.replace("exclude_models", "exclude_model"), "exclude_model is not a setting"),
    "the agent misspelled": (lambda t: t.replace("opencode", "Opencode"), "exclude_dirs.Opencode is not a setting"),
    "a list without an agent": (lambda t: "retire:\n  exclude_dirs: [{lab}]\n", "must name an agent"),
    "a folder without a list": (lambda t: t.replace("opencode: [{lab}]", "opencode: {lab}"), "opencode must be a list"),
    "a number": (lambda t: t.replace("opencode: [{lab}]", "opencode: [5]"), "opencode must be a list"),
    "names in one text": (lambda t: t.replace("[weak]", "weak, other"), "must be a list of model names"),
    "a folder that is not there": (lambda t: t.replace("opencode: [{lab}]", "opencode: [{lab}x]"), "does not exist"),
    "a variable": (lambda t: t.replace("opencode: [{lab}]", "opencode: [$HOME/lab]"), "does not exist"),
    "a folder of Grok that is not there": (lambda t: t.replace("grok: [{lab}]", "grok: [{lab}x]"), "exclude_dirs.grok names"),
}


def configure(tmp_path, monkeypatch, text):
    file, lab = tmp_path / "config.yaml", tmp_path / "lab"
    lab.mkdir(exist_ok=True)
    if text is not None:
        file.write_text(text.replace("{lab}", str(lab)))
    monkeypatch.setattr(_core, "_GAIUS_CONFIG_FILE", file)
    monkeypatch.setattr(_core, "_gaius_cfg", _core._load_gaius_config())


@pytest.fixture
def sweep(oc, tmp_path, monkeypatch):
    """`gaius retire` with one session of each harness; returns (exit code, harnesses with a fact)."""
    home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(_core, "PROJECT_DIR", tmp_path / "none")
    monkeypatch.setattr(_core, "EXTRA_SESSIONS_DIR", None)
    monkeypatch.setattr(retire, "OPENCODE_DB", oc.path)
    oc.session("s1")
    oc.answer("s1", ANSWER)
    chat = home / ".grok/sessions/%2Fwork/g1/chat_history.jsonl"
    chat.parent.mkdir(parents=True)
    chat.write_text(json.dumps({"type": "assistant", "content": OTHER}))
    rollout(home / ".codex/sessions", "The index is built once and then read by all three workers of the queue.")

    def go(*args):
        code = 0
        try:
            retire.cmd_retire(list(args))
        except SystemExit as e:
            code = e.code
        return code, {r[0] for r in _core.init_db(_core.DB_PATH).execute("SELECT source FROM facts")}
    return go


@pytest.mark.parametrize("slip", SLIPS)
def test_a_slip_in_the_settings_stops_opencode_and_grok_and_ends_with_one_sentence(
        oc, tmp_path, monkeypatch, capsys, sweep, slip):
    change, words = SLIPS[slip]
    configure(tmp_path, monkeypatch, change(CONFIG))
    only_its_list = "is missing" in words       # Grok does not need OpenCode's list
    assert sweep() == (1, {"grok", "codex"} if only_its_list else {"codex"})
    [said] = [line for line in capsys.readouterr().err.splitlines() if line.startswith("Error: ")]
    assert words in said
    with pytest.raises(RetireSettingsError):        # also for whoever calls the reader directly
        run(oc)
    root = tmp_path / "home/.grok/sessions"
    if only_its_list:
        assert [p.name for p in _discover_grok_sessions(root)] == ["g1"]
    else:
        with pytest.raises(RetireSettingsError):
            list(_discover_grok_sessions(root))
    monkeypatch.setattr(retire, "init_db", lambda: pytest.fail("the store was opened"))
    with pytest.raises(SystemExit) as end:
        retire.cmd_opencode_retire(["--database", str(oc.path)])
    assert end.value.code == 1
    if not only_its_list:
        with pytest.raises(SystemExit) as end:
            retire.cmd_grok_retire(["--sessions-dir", str(root)])
        assert end.value.code == 1


def test_grok_is_read_once_the_settings_are_right(tmp_path, monkeypatch, sweep):
    configure(tmp_path, monkeypatch, CONFIG + "other: [1, 2\n")
    assert sweep() == (1, {"codex"})
    configure(tmp_path, monkeypatch, CONFIG)
    assert sweep() == (0, {"grok", "codex", "opencode"})


def test_grok_alone_needs_no_list_of_opencode(tmp_path, monkeypatch, sweep):
    configure(tmp_path, monkeypatch, None)
    retire.cmd_grok_retire(["--sessions-dir", str(tmp_path / "home/.grok/sessions")])
    facts = _core.init_db(_core.DB_PATH).execute("SELECT source FROM facts").fetchall()
    assert [f[0] for f in facts] == ["grok"]


def test_a_key_twice_elsewhere_in_the_file_is_not_ours(tmp_path, monkeypatch, sweep):
    configure(tmp_path, monkeypatch, CONFIG + "other: {a: 1, a: 2}\n")
    assert sweep()[0] == 0


def test_clear_settings_let_all_three_through(tmp_path, monkeypatch, capsys, sweep):
    configure(tmp_path, monkeypatch, CONFIG)
    assert sweep() == (0, {"grok", "codex", "opencode"})
    assert "Error" not in capsys.readouterr().err


def test_without_opencode_on_the_machine_no_yes_is_needed(oc, tmp_path, monkeypatch, sweep):
    monkeypatch.setattr(retire, "OPENCODE_DB", tmp_path / "no.db")
    configure(tmp_path, monkeypatch, None)
    assert sweep() == (0, {"grok", "codex"})


# ── left out once, left out for good ──────────────────────────────────────────

@pytest.mark.parametrize("how", ["folder", "mark"])
def test_a_session_left_out_once_stays_out_when_it_moves(oc, tmp_path, monkeypatch, how):
    lab = tmp_path / "lab"
    lab.mkdir()
    monkeypatch.setattr(_core, "_gaius_cfg", settings([lab]))
    oc.session("s1", **(dict(folder=str(lab)) if how == "folder" else dict(meta={"gaiusBlind": True})))
    oc.answer("s1", ANSWER)
    oc.session("s2")
    run(oc)
    oc.db.execute("UPDATE session_v2 SET directory = '/work/app', metadata = NULL")
    oc.session("later", parent="s1")
    oc.answer("later", OTHER)
    conn = run(oc)
    assert facts(conn) == []
    assert {r[0] for r in conn.execute("SELECT uuid FROM left_out_sessions WHERE agent = 'opencode'")} == {"s1", "later"}
    conn.execute("DELETE FROM left_out_sessions")           # the way back in
    conn.commit()
    assert set(facts(run(oc))) == {ANSWER, OTHER}


def test_a_dry_run_remembers_and_stores_nothing(oc, tmp_path, monkeypatch, capsys):
    lab = tmp_path / "lab"
    lab.mkdir()
    monkeypatch.setattr(_core, "_gaius_cfg", settings([lab]))
    oc.session("s1", folder=str(lab))
    oc.session("s2")
    oc.answer("s2", ANSWER)
    retire.cmd_opencode_retire(["--database", str(oc.path), "--dry-run"])
    assert "s2: 1 events" in capsys.readouterr().out
    conn = _core.init_db(_core.DB_PATH)
    for table in ("facts", "sessions", "left_out_sessions"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert not [p for p in _core.STAGING_DIR.rglob("*") if p.is_file()]


@pytest.mark.parametrize("mark, out", [(True, True), ("true", True), ("True", True), (1, True),
                                       (False, False), ("false", False), (0, False), (None, False)])
def test_the_blind_mark_counts_in_every_way_it_is_written(oc, mark, out):
    oc.session("s1", meta={"gaiusBlind": mark})
    assert [p.name for p in _discover_opencode_sessions(oc.path)] == ([] if out else ["s1"])


def test_each_run_says_how_many_sessions_are_left_out_and_where_to_undo_it(oc, tmp_path, monkeypatch, capsys, sweep):
    configure(tmp_path, monkeypatch, CONFIG.replace("grok: [{lab}]", f"grok: [{tmp_path}]"))
    sweep()
    assert "Left out" not in capsys.readouterr().out.replace("Left out by model", "")
    oc.session("s2", folder=str(tmp_path / "lab"))
    oc.session("s3", parent="s2")
    oc.session("s4", meta={"gaiusBlind": True})
    folder = tmp_path / "home/.grok/sessions" / quote(str(tmp_path / "app"), safe="") / "g2"
    folder.mkdir(parents=True)
    (folder / "chat_history.jsonl").write_text("{}")
    for _ in range(2):              # also when nothing new is left out
        sweep()
        said = capsys.readouterr().out
        assert "Left out by folder or mark: 3 OpenCode sessions" in said and "left_out_sessions" in said
        assert "Left out by folder: 1 Grok sessions (retire.exclude_dirs.grok" in said


def test_a_fork_of_a_left_out_session_is_left_out(oc):
    oc.session("s1", meta={"gaiusBlind": True})
    oc.session("child", parent="s1")
    oc.session("fork", fork="child")
    oc.session("fork of the fork", fork="fork")
    oc.session("origin is gone", fork="deleted")
    oc.session("free", fork="other")
    oc.session("other")
    assert {p.name for p in _discover_opencode_sessions(oc.path)} == {"free", "other", "origin is gone"}
    assert "origin is gone" not in {p.name for p in _discover_opencode_sessions(oc.path, {"deleted"})}


# ── a fact of another harness is not touched ──────────────────────────────────

YES = "The storage controller restarts the volume server after a missed health check on node three."
NO = "The storage controller restarts the volume server after a missed health check on node three: broken."


def older(conn, agent, text):
    _core.upsert_fact(conn, domain="general", fact_key=f"{agent}{len(text)}", fact_text=text, agent=agent,
                      session_uuid="0" * 8 + agent, provenance="inference", source=agent)
    return conn.execute("SELECT max(id) FROM facts").fetchone()[0]


def same_domain(monkeypatch):
    monkeypatch.setattr(retire, "tag_domains_from_specs", lambda text, specs: ["general"])


def test_an_opencode_fact_against_another_harness_points_and_does_not_write(oc, monkeypatch):
    same_domain(monkeypatch)
    conn = _core.init_db(_core.DB_PATH)
    old = older(conn, "claude", YES)
    before = conn.execute("SELECT * FROM facts").fetchall()
    oc.session("s1")
    oc.answer("s1", NO)
    conn = run(oc)
    assert [tuple(r) for r in conn.execute("SELECT * FROM facts WHERE id = ?", (old,))] == [tuple(r) for r in before]
    assert tuple(conn.execute("SELECT conflict_with, review_state FROM facts WHERE source = 'opencode'").fetchone()) == (
        str(old), "pending")


def test_two_opencode_facts_still_point_at_each_other(oc, monkeypatch):
    same_domain(monkeypatch)
    oc.session("s1")
    oc.answer("s1", YES)
    oc.answer("s1", NO)
    assert [r[0] for r in run(oc).execute("SELECT conflict_with FROM facts ORDER BY id")] == ["2", "1"]


@pytest.mark.parametrize("agent, rows", [("claude", 2), ("opencode", 1)])
def test_a_similar_fact_is_confirmed_only_when_it_is_our_own(oc, monkeypatch, agent, rows):
    pytest.importorskip("sqlite_vec")       # not on the CI runner
    from gaius import facts as store
    monkeypatch.setattr(store, "HAS_SQLITE_VEC", True)
    monkeypatch.setattr(store, "_embed_text", lambda text: [1.0] + [0.0] * (store._EMBED_DIM - 1))
    monkeypatch.setattr(store, "_check_contradiction", lambda *a: None)
    conn = _core.init_db(_core.DB_PATH)
    old = older(conn, agent, ANSWER)
    assert conn.execute("SELECT count(*) FROM fact_embeddings").fetchone()[0] == 1
    before = tuple(conn.execute("SELECT * FROM facts").fetchone())
    oc.session("s1")
    oc.answer("s1", ANSWER)
    conn = run(oc)
    assert conn.execute("SELECT count(*) FROM facts").fetchone()[0] == rows
    after = tuple(conn.execute("SELECT * FROM facts WHERE id = ?", (old,)).fetchone())
    assert (after == before) == (agent == "claude")


# ── a run that is stopped ─────────────────────────────────────────────────────

@pytest.mark.parametrize("known", [True, False])
@pytest.mark.parametrize("error", [KeyboardInterrupt, sqlite3.OperationalError("database is locked")])
def test_an_answer_survives_a_run_that_fails_before_it_is_stored(oc, monkeypatch, known, error):
    oc.session("s1")
    if known:
        oc.answer("s1", ANSWER)
        run(oc)
    oc.answer("s1", OTHER)
    real = retire.upsert_fact

    def fails(*args, **kw):
        raise error
    monkeypatch.setattr(retire, "upsert_fact", fails)
    try:
        run(oc)
    except KeyboardInterrupt:
        pass
    assert _core.init_db(_core.DB_PATH).execute("SELECT count(*) FROM sessions").fetchone()[0] == int(known)
    monkeypatch.setattr(retire, "upsert_fact", real)
    assert OTHER in facts(run(oc))


# ── models that give no facts ─────────────────────────────────────────────────

def facts(conn):
    return [r[0] for r in conn.execute("SELECT fact_text FROM facts ORDER BY id")]


def test_answers_of_an_excluded_model_are_counted_and_read_when_the_setting_is_emptied(oc, monkeypatch, capsys):
    oc.session("mixed")
    oc.answer("mixed", ANSWER, model="weak")
    oc.answer("mixed", OTHER, model="good")
    oc.session("only")
    third = "The certificate is renewed ten days before it ends, by the job on the first node."
    oc.answer("only", third, model="weak")
    monkeypatch.setattr(_core, "_gaius_cfg", settings(models=["weak", "wrong-name"]))
    for _ in range(2):          # a second read brings nothing back and counts the same
        conn = run(oc)
        assert facts(conn) == [OTHER]
        assert "Left out by model: weak 2, wrong-name 0" in capsys.readouterr().out
    assert [r[0] for r in conn.execute("SELECT uuid FROM sessions")] == ["mixed"]
    monkeypatch.setattr(_core, "_gaius_cfg", settings(models=[]))
    assert facts(run(oc)) == [OTHER, ANSWER, third]
    assert "Left out" not in capsys.readouterr().out


def test_a_fact_stored_before_the_model_was_excluded_stays_and_is_not_counted(oc, monkeypatch, capsys):
    oc.session("s1")
    oc.answer("s1", ANSWER, model="weak")
    run(oc)
    monkeypatch.setattr(_core, "_gaius_cfg", settings(models=["weak"]))
    assert facts(run(oc)) == [ANSWER]
    assert "Left out by model: weak 0" in capsys.readouterr().out


def test_a_model_is_matched_by_its_whole_name_without_provider_and_variant(oc, monkeypatch):
    monkeypatch.setattr(_core, "_gaius_cfg", settings(models=["weak", "org/named"]))
    oc.session("s1")
    for i, (name, provider, variant) in enumerate([
            ("weak", "one", "high"), ("weak", "two", "max"), ("org/named", "x", None),
            ("weak-free", "one", None), ("Weak", "one", None), ("one/weak", "one", None), ("named", "org", None)]):
        oc.answer("s1", f"Table {i} holds the parked messages of queue number {i * 7}, and nothing else.",
                  model=None)
        oc.db.execute("UPDATE session_message SET data = json_set(data, '$.model', json(?)) WHERE id = ?",
                      (json.dumps(dict(id=name, providerID=provider, variant=variant)), f"m{oc.n}"))
    run(oc)
    staged = (_core.STAGING_DIR / "opencode-facts/s1.jsonl").read_text().splitlines()
    assert {json.loads(line)["model_version"] for line in staged} == {"weak-free", "Weak", "one/weak", "named"}


# ── the time of a Grok fact ───────────────────────────────────────────────────

def grok(tmp_path, prompts, history, sid="g1", turns=()):
    folder = tmp_path / "sessions" / "%2Fwork%2Fapp" / sid
    folder.mkdir(parents=True)
    chat = []
    for prompt, text in prompts:
        chat += [{"type": "user", "content": f"<user_query>\n{prompt}\n</user_query>"},
                 {"type": "assistant", "content": text}]
    (folder / "chat_history.jsonl").write_text("".join(json.dumps(r) + "\n" for r in chat))
    (folder / "summary.json").write_text(json.dumps({"info": {"id": sid}, "updated_at": "2026-12-31T00:00:00Z"}))
    if history is not None:
        (folder.parent / "prompt_history.jsonl").write_text(
            "".join(json.dumps(dict(session_id=s, timestamp=t, prompt=p)) + "\n" for s, t, p in history))
    with open(folder / "updates.jsonl", "w") as f:
        for hour, said in turns:
            ms = 1_790_000_000_000 + hour * 3_600_000
            for kind, texts in (("user_message_chunk", ("a", "b")), ("agent_message_chunk", said)):
                for text in texts:
                    f.write(json.dumps({"timestamp": 5, "params": {
                        "update": {"sessionUpdate": kind, "content": {"type": "text", "text": text}},
                        "_meta": {"agentTimestampMs": ms}}}) + "\n")
                    ms += 60_000
            f.write("damaged _message_chunk\n")
    return folder


def said_at(folder):
    events = parse_grok_events(folder)
    assert [e["timestamp"] for e in events] == [e["said_at"] or "" for e in events]
    return [e["said_at"] for e in events]


def test_a_grok_fact_has_the_time_of_its_own_prompt(tmp_path):
    folder = grok(tmp_path, [("first", ANSWER), ("second", OTHER)],
                  [("g0", "2026-12-01T00:00:00Z", "first"), ("g1", "2026-12-02T00:00:00Z", "first"),
                   ("g1", "2026-12-03T00:00:00Z", "unrelated"), ("g1", "2026-12-04T00:00:00Z", "second")])
    assert said_at(folder) == ["2026-12-02T00:00:00Z", "2026-12-04T00:00:00Z"]


TEN, ELEVEN = "2026-12-02T10:00:00Z", "2026-12-02T11:00:00Z"
UNCLEAR = {     # the chat, and the prompts the history has
    "sent twice": ([("go on", ANSWER), ("go on", OTHER)], [("go on", TEN), ("go on", ELEVEN)]),
    "the first was cut from the history": ([("go on", ANSWER), ("go on", OTHER)], [("go on", ELEVEN)]),
    "undone and sent again": ([("go on", ANSWER)], [("go on", TEN), ("go on", ELEVEN)]),
    "another prompt was cut": ([("first", ANSWER), ("go on", OTHER)], [("go on", ELEVEN)]),
}


@pytest.mark.parametrize("case", UNCLEAR)
def test_an_unclear_time_comes_from_the_turn_of_the_answer_or_stays_empty(tmp_path, case):
    prompts, history = UNCLEAR[case]
    history = [("g1", stamp, prompt) for prompt, stamp in history]
    assert said_at(grok(tmp_path / "without", prompts, history)) == [None] * len(prompts)
    turns = [(i, (text[:20], text[20:])) for i, (_, text) in enumerate(prompts)]
    assert said_at(grok(tmp_path / "with", prompts, history, turns=turns)) == [
        f"2026-09-21T{14 + i - 1:02}:13:20+00:00" for i in range(1, len(prompts) + 1)]
    twice = turns + [(9, (prompts[0][1],))]                 # the first answer is in two turns
    assert said_at(grok(tmp_path / "twice", prompts, history, turns=twice))[0] is None


@pytest.mark.parametrize("history", [None, [("g1", "2024-01-01T00:00:00Z", "again")]])
def test_an_unknown_grok_time_stays_unknown(tmp_path, history):
    [event] = parse_grok_events(grok(tmp_path, [("again", ANSWER)], history))
    assert (event["said_at"], event["timestamp"]) == (None, "")


def test_the_time_reaches_new_facts_only(tmp_path):
    folder = grok(tmp_path, [("again", ANSWER)], [("g1", "2026-12-02T00:00:00Z", "again")])
    conn = _core.init_db(_core.DB_PATH)

    def sweep():
        retire._retire_event_sessions(tmp_path / "sessions", parse_grok_events, "grok-facts", "grok", conn,
                                      discover_fn=_discover_grok_sessions)
    _core.upsert_fact(conn, domain="general", fact_key=parse_grok_events(folder)[0]["fact_key"],
                      fact_text=ANSWER, agent="grok", session_uuid="older", provenance="inference")
    sweep()
    assert [tuple(r) for r in conn.execute("SELECT said_at, confirmation_count FROM facts")] == [(None, 2)]
    grok(tmp_path, [("later", OTHER)], [("g2", "2026-12-05T00:00:00Z", "later")], sid="g2")
    sweep()
    row = conn.execute("SELECT said_at, first_seen FROM facts WHERE fact_text = ?", (OTHER,)).fetchone()
    assert row[0] == "2026-12-05T00:00:00Z" and row[1] > row[0]


# ── what Codex says about its own sessions ────────────────────────────────────

def rollout(root, text, sid="c1", **meta):
    path = root / "2026/12/29" / f"rollout-{sid}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in (
        {"type": "session_meta", "payload": {"id": sid, "timestamp": "2026-12-29T00:00:00Z", **meta}},
        {"type": "response_item", "payload": {"type": "message", "role": "assistant",
                                              "content": [{"type": "output_text", "text": text}]}})))
    return path


@pytest.mark.parametrize("meta, given", [
    ({"thread_source": "guardian_review"}, 0),
    ({"source": {"subagent": {"other": "guardian"}}}, 0),
    ({"source": {"subagent": {"thread_spawn": {}}}, "thread_source": "subagent"}, 1),
    ({"source": "cli", "thread_source": "user"}, 1),
    ({}, 1),
])
def test_an_approval_check_of_codex_gives_no_facts(tmp_path, meta, given):
    verdict = json.dumps({"risk_level": "low", "outcome": "allow", "rationale": "It only reads files."})
    assert len(parse_codex_events(rollout(tmp_path, verdict, **meta))) == given


def test_a_real_session_that_mentions_a_check_later_is_kept(tmp_path):
    path = rollout(tmp_path, ANSWER, source="cli")
    path.write_text(path.read_text() + json.dumps(
        {"type": "session_meta", "payload": {"id": "c2", "thread_source": "guardian_review"}}) + "\n")
    assert len(parse_codex_events(path)) == 1


def test_grok_and_codex_sessions_that_grew_are_read_again_by_the_sweep(tmp_path, monkeypatch, sweep):
    sweep()
    new = "The worker on the second node takes over when the first one has been silent for a minute."
    with open(tmp_path / "home/.grok/sessions/%2Fwork/g1/chat_history.jsonl", "a") as f:
        f.write("\n" + json.dumps({"type": "assistant", "content": new}))
    path = rollout(tmp_path / "home/.codex/sessions", "The mail certificate comes from the second issuer since March.")
    assert path.exists()
    sweep()
    assert _core.init_db(_core.DB_PATH).execute("SELECT count(*) FROM facts").fetchone()[0] == 5


def test_codex_and_grok_answers_pass_the_whole_credential_filter(tmp_path):
    secret = "The router now asks for the password: " + "x7Kp2" + "Qw9Zr4Lm8" + " when somebody logs in from outside."
    assert parse_codex_events(rollout(tmp_path / "codex", secret)) == []
    assert parse_grok_events(grok(tmp_path, [("one", secret)], None)) == []
