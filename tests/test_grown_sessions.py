"""A Codex or Grok session that grows after it was read.

Run:
    pytest tests/test_grown_sessions.py -v
"""
import json
import os
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

os.environ["GAIUS_CONFIG"] = "/dev/null"
sys.path.insert(0, str(Path(__file__).parent.parent))

import gaius._core as _core  # noqa: E402
from gaius import parsers, retire  # noqa: E402
from gaius.parsers import fork_of, parse_codex_events, parse_grok_events  # noqa: E402

A = "The queue retries five times and then parks the message in the dead letter table."
B = "Backups run every night at two and are kept for thirty days on the second disk."
C = "The certificate is renewed ten days before it ends, by the job on the first node."
D = "Logs older than a week are packed and moved to the cold bucket every Sunday morning."
REMARK = "I am looking at the settings of the queue now and will then read the worker's log."


class Codex:
    name, parse = "codex", staticmethod(parse_codex_events)

    def __init__(self, tmp_path):
        self.root = tmp_path / "codex"

    def path(self, sid):
        return self.root / "2026/12/29" / f"rollout-{sid}.jsonl"

    def say(self, sid, *texts, phase="final_answer"):
        path = self.path(sid)
        path.parent.mkdir(parents=True, exist_ok=True)
        rows = [] if path.exists() else [{"type": "session_meta", "payload": {"id": sid, "timestamp": "2026-12-29T00:00:00Z"}}]
        for t in texts:
            rows += [{"type": "response_item", "payload": {"type": "message", "role": "user", "content": [
                         {"type": "input_text", "text": f"Question {t[:9]}?"}]}},
                     {"type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": phase,
                                                           "content": [{"type": "output_text", "text": t}]}}]
        with open(path, "a") as f:
            f.writelines(json.dumps(r) + "\n" for r in rows)

    def file(self, sid):
        return self.path(sid)

    def fork(self, parent, sid, *texts, start=False, **meta):
        """A new session that begins with a copy of its parent's file, as Codex writes a sub-agent's."""
        copy = self.path(parent).read_text().splitlines()
        meta = {"id": sid, "forked_from_id": parent, **meta}
        if start:
            meta["subagent_history_start_ordinal"] = len(copy) + 1
        rows = [json.dumps({"type": "session_meta", "payload": meta}), *copy]
        self.path(sid).write_text("".join(f"{r}\n" for r in rows))
        self.say(sid, *texts)

    def gone(self, sid):
        self.path(sid).unlink()

    def retire(self, *args):
        retire.cmd_codex_retire(["--sessions-dir", str(self.root), *args])


class Grok(Codex):
    name, parse = "grok", staticmethod(parse_grok_events)

    def __init__(self, tmp_path):
        self.root = tmp_path / "grok"

    def path(self, sid):
        return self.root / "%2Fwork" / f"rollout-{sid}"

    def file(self, sid):
        return self.path(sid) / "chat_history.jsonl"

    def say(self, sid, *texts):
        self.path(sid).mkdir(parents=True, exist_ok=True)
        with open(self.file(sid), "a") as f:
            for t in texts:
                f.write(json.dumps({"type": "user", "content": f"<user_query>Question {t[:9]}?</user_query>"}) + "\n")
                f.write(json.dumps({"type": "assistant", "content": t}) + "\n")

    def fork(self, parent, sid, *texts):
        """A resumed sub-agent of Grok: the parent's lines, and its name in the summary."""
        shutil.copytree(self.path(parent), self.path(sid))
        name = self.path(parent).name
        (self.path(sid) / "summary.json").write_text(json.dumps({"info": {"id": sid}, "parent_session_id": name}))
        self.say(sid, *texts)

    def gone(self, sid):
        shutil.rmtree(self.path(sid))

    def retire(self, *args):
        retire.cmd_grok_retire(["--sessions-dir", str(self.root), *args])


@pytest.fixture(params=[Codex, Grok])
def h(request, tmp_path, monkeypatch):
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(_core, "STAGING_DIR", tmp_path / "staged")
    monkeypatch.setattr(_core, "_gaius_cfg", {})
    monkeypatch.setattr("gaius.facts._find_semantic_duplicate", lambda *a, **k: None)
    return request.param(tmp_path)


def rows(sql="SELECT fact_text FROM facts WHERE tombstoned_at IS NULL ORDER BY id"):
    conn = _core.init_db(_core.DB_PATH)
    found = [r[0] if len(r) == 1 else tuple(r) for r in conn.execute(sql)]
    conn.close()
    return found


def write(sql):
    conn = _core.init_db(_core.DB_PATH)
    conn.execute(sql)
    conn.commit()
    conn.close()


@contextmanager
def unreadable(path, monkeypatch):
    """Not by its mode: CI runs as root, and root reads the file all the same."""
    def refuse(file, *args, **more):
        if Path(file) == path:
            raise PermissionError(13, "Permission denied", str(path))
        return open(file, *args, **more)
    with monkeypatch.context() as m:
        m.setattr(parsers, "open", refuse, raising=False)
        yield


def as_before(h, sid):
    """The row an older version left: read, but nothing about the file."""
    write(f"UPDATE sessions SET read_stamp = NULL, read_answers = NULL WHERE uuid = 'rollout-{sid}'")


def test_a_grown_session_keeps_its_facts_and_adds_the_new_answer(h):
    h.say("s", A)
    h.retire()
    before = rows("SELECT * FROM facts")
    h.say("s", B)
    h.retire()
    assert rows() == [A, B]
    assert rows("SELECT * FROM facts")[0] == before[0]
    assert len((_core.STAGING_DIR / f"{h.name}-facts/rollout-s.jsonl").read_text().splitlines()) == 2


def test_only_changed_files_are_read(h, monkeypatch):
    h.say("s", A)
    h.say("other", B)
    h.retire()
    h.say("s", C)
    read = []

    def parse(path):
        read.append(path.stem)
        return h.parse(path)
    monkeypatch.setattr(retire, f"parse_{h.name}_events", parse)
    h.retire()
    h.retire()
    assert read == ["rollout-s"]


def test_a_session_that_grew_without_an_answer_is_not_read_twice(h, monkeypatch):
    h.say("s", A)
    h.retire()
    h.say("s")
    with open(h.file("s"), "a") as f:
        f.write("{}\n")
    read = []
    monkeypatch.setattr(retire, f"parse_{h.name}_events", lambda p: read.append(p) or h.parse(p))
    h.retire()
    h.retire()
    assert len(read) == 1


def test_a_change_that_keeps_the_size_is_seen(h):
    h.say("s", A)
    h.retire()
    old = h.file("s").stat()
    h.file("s").write_text(h.file("s").read_text().replace("five", "nine"))
    os.utime(h.file("s"), ns=(old.st_atime_ns, old.st_mtime_ns + 1))
    assert h.file("s").stat().st_size == old.st_size
    h.retire()
    assert rows() == [A, A.replace("five", "nine")]


@pytest.mark.parametrize("take_out", ["UPDATE facts SET tombstoned_at = 'now', tombstone_reason = 'wrong'",
                                      "DELETE FROM facts", "UPDATE facts SET fact_key = 'merged into another'"])
def test_what_a_reviewer_took_out_stays_out(h, take_out):
    h.say("s", A)
    h.retire()
    write(take_out)
    left = rows()
    (_core.STAGING_DIR / f"{h.name}-facts/rollout-s.jsonl").unlink()
    for new in (B, C):
        h.say("s", new)
        h.retire()
    assert rows() == left + [B, C]


def test_the_same_answer_under_another_prompt_is_not_new(h):
    """A compacted session can lose or shorten the prompt; the key of the answer then changes."""
    h.say("s", A)
    h.retire()
    write("UPDATE facts SET tombstoned_at = 'now', tombstone_reason = 'wrong'")
    h.file("s").write_text(h.file("s").read_text().replace("Question", "Summary"))
    h.say("s", B)
    h.retire()
    assert rows() == [B]


def test_a_first_look_that_failed_brings_nothing_back(h, monkeypatch):
    """The first look at an old session fails: it is not noted, and the next run makes the first look."""
    h.say("s", A)
    h.retire()
    as_before(h, "s")
    h.say("s", B)
    os.utime(h.file("s"), (4e9, 4e9))
    with unreadable(h.file("s"), monkeypatch):
        h.retire()
    assert rows("SELECT read_stamp FROM sessions") == [None]
    h.retire()                              # B is passed over
    h.say("s", C)
    h.retire()
    assert rows() == [A, C]


def test_no_catching_up_for_a_session_read_before(h, capsys):
    h.say("s", A)
    h.say("quiet", D)
    h.retire()
    as_before(h, "s")
    as_before(h, "quiet")
    h.say("s", B)
    os.utime(h.file("s"), (4e9, 4e9))       # written to after it was read
    capsys.readouterr()
    h.retire("--dry-run")
    assert rows("SELECT count(*) FROM sessions WHERE read_stamp IS NULL") == [2]
    h.retire()
    out = capsys.readouterr().out
    assert out.count("Followed from now on: 1 sessions") == 2
    assert sorted(rows()) == sorted([A, D])
    h.say("s", C)                           # it grows again: C is new, B stays passed over
    h.say("quiet", C + " Quietly.")
    h.retire()
    assert sorted(rows()) == sorted([A, D, C, C + " Quietly."])
    h.say("s", C + " Again.")               # and B stays passed over at the read after that
    h.retire()
    assert B not in rows()


def test_an_unchanged_old_session_is_not_read_at_all(h, monkeypatch):
    h.say("s", A)
    h.retire()
    as_before(h, "s")
    monkeypatch.setattr(retire, f"parse_{h.name}_events", lambda p: pytest.fail("read"))
    h.retire()
    assert rows("SELECT read_stamp IS NOT NULL FROM sessions") == [1]


def test_a_line_written_during_the_read_is_found_next_time(h, monkeypatch):
    h.say("s", A)

    def parse(path):
        events = h.parse(path)
        monkeypatch.undo_once()
        h.say("s", B)
        return events
    monkeypatch.undo_once = lambda: setattr(retire, f"parse_{h.name}_events", h.parse)
    monkeypatch.setattr(retire, f"parse_{h.name}_events", parse)
    h.retire()
    assert rows() == [A]
    h.retire()
    assert rows() == [A, B]


def test_a_run_that_stops_halfway_loses_nothing(h, monkeypatch):
    h.say("s", A)
    h.retire()
    h.say("s", B, C)
    store, calls = retire.upsert_fact, []

    def stop_at_second(*args, **more):
        calls.append(1)
        if len(calls) == 2:
            raise KeyboardInterrupt
        return store(*args, **more)
    monkeypatch.setattr(retire, "upsert_fact", stop_at_second)
    with pytest.raises(KeyboardInterrupt):
        h.retire()
    monkeypatch.setattr(retire, "upsert_fact", store)
    h.retire()
    assert rows() == [A, B, C]


def test_a_file_that_is_gone_costs_only_itself(h, monkeypatch, capsys):
    h.say("gone", A)
    h.say("here", B)
    real = retire._read_stamp

    def stamp(path):
        if path.stem == "rollout-gone":
            raise FileNotFoundError("gone")
        return real(path)
    monkeypatch.setattr(retire, "_read_stamp", stamp)
    h.retire()
    assert rows() == [B]
    assert "rollout-gone" in capsys.readouterr().err


def test_a_dry_run_leaves_a_grown_session_to_the_real_one(h):
    h.say("s", A)
    h.retire()
    with open(h.file("s"), "a") as f:
        f.write("{}\n")
    state = rows("SELECT read_stamp FROM sessions")
    h.retire("--dry-run")
    h.say("s", B)
    h.retire("--dry-run")
    assert rows("SELECT read_stamp FROM sessions") == state and rows() == [A]
    h.retire()
    assert rows() == [A, B]


def test_plain_retire_follows_both(h, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / f".{h.name}").mkdir(parents=True)
    h.root = home / f".{h.name}" / "sessions"
    monkeypatch.setattr(Path, "home", lambda: home)
    monkeypatch.setattr(_core, "PROJECT_DIR", tmp_path / "none")
    monkeypatch.setattr(_core, "EXTRA_SESSIONS_DIR", None)
    monkeypatch.setattr(retire, "OPENCODE_DB", tmp_path / "none.db")
    h.say("s", A)
    retire.cmd_retire([])
    h.say("s", B)
    retire.cmd_retire([])
    assert rows() == [A, B]


def test_codex_commentary_is_no_fact_and_a_message_without_a_phase_is(tmp_path):
    codex = Codex(tmp_path)
    codex.say("s", REMARK, phase="commentary")
    codex.say("s", A)
    codex.say("s", B, phase=None)
    assert [e["description"] for e in parse_codex_events(codex.path("s"))] == [A, B]


def test_stored_commentary_stays(tmp_path, monkeypatch):
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(_core, "STAGING_DIR", tmp_path / "staged")
    codex = Codex(tmp_path)
    codex.say("s", REMARK)                  # stored as an answer, as older versions did
    codex.retire()
    codex.path("s").write_text(codex.path("s").read_text().replace("final_answer", "commentary"))
    codex.say("s", A)
    codex.retire()
    assert rows() == [REMARK, A]


def test_an_answer_that_could_not_be_stored_is_tried_again(h, monkeypatch):
    h.say("s", A)
    h.retire()
    h.say("s", B)
    real = retire.upsert_fact

    def locked(*args, **kw):
        raise RuntimeError("database is locked")
    monkeypatch.setattr(retire, "upsert_fact", locked)
    h.retire()
    monkeypatch.setattr(retire, "upsert_fact", real)
    h.retire()
    assert rows() == [A, B]


def test_a_fork_brings_only_its_own_answers(h):
    h.say("s", A)
    h.retire()
    as_before(h, "s")
    h.say("s", B)
    os.utime(h.file("s"), (4e9, 4e9))
    h.fork("s", "fork", C)                  # sorted before its parent, and read before it
    h.retire()
    assert rows() == [A, C]                 # B was passed over in the parent, and is in the fork
    h.fork("fork", "again", D)              # a fork of a fork
    h.retire()
    assert rows() == [A, C, D]
    h.say("fork", D + " Really.")
    h.retire()
    assert rows() == [A, C, D, D + " Really."]


def test_a_fork_of_a_session_never_read_leaves_the_answers_to_it(h):
    h.say("s", A)
    h.fork("s", "fork", C)
    h.retire()
    assert sorted(rows()) == sorted([A, C])
    staged = {f.stem: f.read_text() for f in (_core.STAGING_DIR / f"{h.name}-facts").iterdir()}
    assert A in staged["rollout-s"] and A not in staged["rollout-fork"]


def test_a_fork_whose_parent_is_gone_starts_now(h, capsys):
    h.say("s", A)
    h.fork("s", "fork", B)
    h.gone("s")
    h.retire()
    assert rows() == [] and "Passed over: 2 answers" in capsys.readouterr().out
    h.say("fork", C)
    h.retire()
    assert rows() == [C]


def test_a_fork_whose_grandparent_is_gone_starts_now(h):
    h.say("s", A)
    h.fork("s", "fork", B)
    h.fork("fork", "again", C)
    h.gone("s")
    h.retire()
    h.say("again", D)
    h.retire()
    assert rows() == [D]


@pytest.mark.parametrize("gone", [True, False])
def test_what_a_gone_or_compacted_parent_said_is_known_from_its_note(h, gone):
    h.say("s", A)
    h.retire()
    as_before(h, "s")
    h.say("s", B)
    os.utime(h.file("s"), (4e9, 4e9))
    h.retire()                              # B is passed over: only the note knows it
    h.fork("s", "fork", C)
    if gone:
        h.gone("s")
    else:
        h.file("s").write_text(h.file("s").read_text().replace(A, "Short.").replace(B, "Short."))
    h.retire()
    assert rows() == [A, C]


def test_a_fork_without_an_answer_of_its_own_is_read_once(h, monkeypatch):
    h.say("s", A)
    h.fork("s", "fork")
    h.retire()
    assert len(rows("SELECT uuid FROM sessions")) == 2
    monkeypatch.setattr(retire, f"parse_{h.name}_events", lambda p: pytest.fail("read"))
    h.retire()


def test_a_fork_whose_parent_cannot_be_read_waits(h, monkeypatch):
    h.say("s", A)
    h.fork("s", "fork", B)
    with unreadable(h.file("s"), monkeypatch):
        h.retire()
    assert rows("SELECT uuid FROM sessions") == []
    h.retire()
    assert sorted(rows()) == sorted([A, B])


def test_codex_says_where_the_own_part_of_a_sub_agent_starts(tmp_path, monkeypatch):
    """Then the parent is not needed, and an answer that both gave is one of the fork too."""
    codex = Codex(tmp_path)
    codex.say("s", A, B)
    codex.fork("s", "fork", B, C, start=True)
    assert [e["description"] for e in parse_codex_events(codex.path("fork"))] == [B, C]
    lines = [json.loads(line) for line in codex.path("fork").read_text().splitlines()]
    numbered = [json.dumps({**line, "ordinal": n}) for n, line in enumerate(lines)]
    del numbered[2:4]                       # a record's own number counts, not its line
    codex.path("fork").write_text("\n".join(numbered) + "\n")
    assert [e["description"] for e in parse_codex_events(codex.path("fork"))] == [B, C]


def test_a_codex_fork_that_points_into_its_parent_has_no_copy(tmp_path):
    codex = Codex(tmp_path)
    codex.say("s", A)
    codex.fork("s", "fork", history_base={"thread_id": "s"})
    codex.fork("s", "copy")
    assert fork_of(codex.path("fork")) == ("s", False) and fork_of(codex.path("copy")) == ("s", True)
    codex.fork("s", "marked", start=True)
    assert fork_of(codex.path("marked")) == ("s", False) and fork_of(codex.path("s")) == (None, False)


@pytest.mark.parametrize("copy_first", [True, False])
@pytest.mark.parametrize("grew_before_copy", [True, False])
def test_a_copied_grok_folder_brings_no_old_answers(tmp_path, monkeypatch, copy_first, grew_before_copy):
    """The same session id below two folders, at the first run after the upgrade and later."""
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(_core, "STAGING_DIR", tmp_path / "staged")
    monkeypatch.setattr(_core, "_gaius_cfg", {})
    grok = Grok(tmp_path)
    grok.say("s", A)
    grok.retire()
    as_before(grok, "s")
    if grew_before_copy:
        grok.say("s", B)
    shutil.copytree(grok.path("s"), grok.root / ("%2Fa" if copy_first else "%2Fz") / "rollout-s")
    grok.say("s", C)
    os.utime(grok.file("s"), (4e9, 4e9))
    grok.retire()
    assert rows() == [A]
    grok.say("s", D)
    grok.retire()
    grok.retire()
    assert rows() == [A, D]


LONG = " ".join(f"{A} {B} {C} {D} Step {n} was checked on node {n}." for n in range(5))


@pytest.mark.parametrize("answer", [A, LONG])
@pytest.mark.parametrize("taken_out", [True, False])
def test_a_session_from_before_the_upgrade_is_compacted_later(h, answer, taken_out):
    """It had not grown, so it is not read at the first look. Its answers are known all the same."""
    h.say("s", answer)
    h.retire()
    if taken_out:
        write("UPDATE facts SET tombstoned_at = 'now', tombstone_reason = 'wrong'")
    left = rows()
    as_before(h, "s")
    h.retire()
    h.file("s").write_text(h.file("s").read_text().replace("Question", "Summary"))
    h.say("s", "Entirely other words about a garden with many flowers and one small pond.")
    h.retire()
    assert rows()[:-1] == left and len(rows()) == len(left) + 1


def test_an_old_session_without_its_staging_file_is_read_for_its_answers(h):
    h.say("s", A)
    h.retire()
    write("UPDATE facts SET tombstoned_at = 'now', tombstone_reason = 'wrong'")
    as_before(h, "s")
    (_core.STAGING_DIR / f"{h.name}-facts/rollout-s.jsonl").unlink()
    h.retire()
    h.file("s").write_text(h.file("s").read_text().replace("Question", "Summary"))
    h.say("s", B)
    h.retire()
    assert rows() == [B]


@pytest.mark.parametrize("own", [True, False])
def test_the_row_and_the_note_are_one_step(h, monkeypatch, own):
    """Stopped between them, a new session would look like one from before the upgrade."""
    h.say("p", D)
    h.retire()
    h.fork("p", "s", *[A][:own])
    real = retire._remember_read

    def stop(*args):
        raise KeyboardInterrupt
    monkeypatch.setattr(retire, "_remember_read", stop)
    with pytest.raises(KeyboardInterrupt):
        h.retire()
    monkeypatch.setattr(retire, "_remember_read", real)
    assert rows("SELECT uuid FROM sessions") == ["rollout-p"]
    h.say("s", B)
    h.retire()
    assert rows() == ([D, A, B] if own else [D, B])


def test_a_file_that_could_not_be_read_is_not_noted_as_read(h, monkeypatch, capsys):
    h.say("s", A)
    h.retire()
    h.say("s", B)
    with unreadable(h.file("s"), monkeypatch):
        h.retire()
    assert "failed to read" in capsys.readouterr().err
    h.retire()                              # and it does not change any more
    assert rows() == [A, B]


def test_one_broken_character_or_line_costs_only_itself(h):
    h.say("s", A)
    with open(h.file("s"), "ab") as f:
        f.write(b"\xe2\x82\n[1]\n7\n")
    h.say("s", B)
    h.retire()
    assert rows() == [A, B]


def test_half_a_line_in_the_staging_file_costs_only_itself(h, capsys):
    """Left by a run that was killed. The next answer starts on a new line."""
    h.say("s", A)
    h.retire()
    staged = _core.STAGING_DIR / f"{h.name}-facts/rollout-s.jsonl"
    with open(staged, "a") as f:
        f.write(staged.read_text()[:50])
    for new in (B, C):
        h.say("s", new)
        h.retire()
        assert f"a broken line in {staged}" in capsys.readouterr().err
    assert rows() == [A, B, C]
    lines = staged.read_text().splitlines()
    assert len(lines) == 4 and [json.loads(line)["description"] for line in lines[2:]] == [B, C]


def test_a_broken_byte_in_the_staging_file_does_not_stop_the_run(h, capsys):
    h.say("s", A)
    h.retire()
    staged = _core.STAGING_DIR / f"{h.name}-facts/rollout-s.jsonl"
    with open(staged, "ab") as f:
        f.write(b'{"fact_key": \xff}\n')
    h.say("s", B)
    h.retire()
    assert f"a broken line in {staged}" in capsys.readouterr().err
    assert rows() == [A, B]
