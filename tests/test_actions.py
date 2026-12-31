"""gaius actions: step parsing, the failed/returned/unknown states, and private output."""
import json
import sqlite3
import time

import pytest

from gaius import actions as A
from gaius import telemetry as t

FAKE_KEY = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setattr(t, "_DB_PATH", tmp_path / "telemetry.db")
    monkeypatch.setattr(t, "_conn", None)

    def call(cid, command, result="post", session="s1", tool="Bash", **kw):
        args = {"command": command} if tool == "Bash" else command
        t.log_tool_event(session, tool, args, event="pre", call_id=cid)
        if result:
            t.log_tool_event(session, tool, args, event=result, call_id=cid, **kw)
    yield call
    if t._conn is not None:
        t._conn.close()
    monkeypatch.setattr(t, "_conn", None)


def run(capsys, *args):
    rc = A.cmd_actions(list(args))
    return rc, capsys.readouterr().out


def rows(capsys, *args):
    rc, out = run(capsys, *args, "--json")
    assert rc == 0
    return json.loads(out)


# ── steps ────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("command, want", [
    ("cd /x && git -C /y fetch -q; git log --oneline | head -3", ["git fetch", "git log"]),
    ("kubectl -n ns get pods -o json | jq .items | wc -l", ["kubectl get | jq"]),
    ("FOO=1 timeout 30 sudo systemctl restart x", ["systemctl restart"]),
    ("python3 -m pytest tests/ 2>&1 | tail -5", ["python3 -m pytest"]),
    ("curl -s https://api.example.com/v1 | python3 -c 'import json,sys; print(json.load(sys.stdin))'",
     ["curl api.example.com | python script (reads JSON)"]),
    ("ls -la; echo done", []),
    # From the real log. Each of these leaked a fragment as if it were a program.
    ("V=$(ansible-vault view f.yml | grep key)", ["ansible-vault view"]),            # was "view"
    ('V="$(kubectl get pods)"', ["kubectl get"]),
    ("for i in 1 2 3; do gh api x; done", ["gh api"]),                               # was "i"
    ('NOTE="a b c" git status', ["git status"]),                                     # was "b"
    ("python3 -c \"import json\nimport os\nprint(1", ["python script"]),             # was "import"
    ("python3 - <<'EOF'\nimport os; f = 1\nopen('a','w').write('x')\nEOF\ngit add a",
     ["python script (writes a file)", "git add"]),
    ("q(){ curl https://a.example.com/$1; }; q x", ["curl a.example.com"]),          # was "q"
])
def test_shell_steps(command, want):
    got = A.shell_steps(command)
    assert got == want


def test_glue_is_named_only_when_asked():
    assert A.shell_steps("ls /nope | head") == []
    assert A.shell_steps("ls /nope | head", glue=True) == ["ls"]


def test_a_command_cut_by_the_cap_still_parses(log):
    stored = t.redact_args({"command": "git fetch && python3 -c \"" + "x = 1\n" * 2000})
    assert "chars]" in stored
    assert A.steps_of("Bash", stored) == ["git fetch", "python script"]


def test_parsing_stays_linear_on_open_quotes():
    start = time.monotonic()
    A.shell_steps('a "' * 20_000 + "'" + '\\"' * 20_000)
    A.shell_steps("cat <<EOF\n" * 2_000)
    assert time.monotonic() - start < 5


# ── states ───────────────────────────────────────────────────────────────────
def test_a_missing_result_is_unknown_not_failed(log, capsys):
    log("ok", "git status")
    log("bad", "git push", result="fail", exit_code=1, error_kind="exit")
    log("blocked", "git rebase", result=None)
    out = rows(capsys)
    assert {r["call_id"]: r["state"] for r in out["rows"]} == {
        "ok": "returned", "bad": "failed", "blocked": "unknown"}
    assert (out["coverage"]["returned"], out["coverage"]["failed"], out["coverage"]["unknown"]) == (1, 1, 1)
    assert [r["step"] for r in rows(capsys, "--failed")["rows"]] == ["git push"]


def test_a_returned_call_with_a_reported_exit_code_is_failed(log, capsys):
    # Some harnesses send every result down the same hook, with the code in a field.
    log("g", "make", exit_code=2)
    assert rows(capsys)["rows"][0]["state"] == "failed"


def test_failed_names_the_call_that_worked_next_in_the_same_session(log, capsys):
    log("f1", "kubectl get podz", result="fail", exit_code=1, error_kind="exit")
    log("other", "kubectl get pods", session="s2")
    log("w1", "kubectl get pods")
    row = rows(capsys, "--failed")["rows"][0]
    assert (row["example"], row["then_returned"], row["failed"], row["calls"]) == ("f1", "w1", 1, 3)


def test_failed_ranks_above_the_average_rate_not_by_volume(log, capsys):
    for i in range(40):
        log(f"c{i}", "git status", result="fail" if i < 4 else "post")
    for i in range(3):
        log(f"r{i}", "helm upgrade x", result="fail")
    assert rows(capsys, "--failed")["rows"][0]["step"] == "helm upgrade"


def test_repeated_needs_several_sessions(log, capsys):
    for i in range(9):
        log(f"one{i}", "go test ./...", session="s1")
    for i in range(3):
        log(f"many{i}", "gh api x | jq .", session=f"s{i}")
    assert [r["step"] for r in rows(capsys, "--repeated")["rows"]] == ["gh api | jq"]


# ── search and output ────────────────────────────────────────────────────────
def test_search_is_literal_and_reads_the_command_not_its_json(log, capsys):
    log("a", 'grep "100%" f')
    log("b", "grep 100 f")
    assert [r["call_id"] for r in rows(capsys, "--search", 'GREP "100%"')["rows"]] == ["a"]
    assert rows(capsys, "--search", ".*")["rows"] == []


def test_output_is_redacted_again_and_escapes_control_characters(log, capsys):
    log("k", "echo hi")
    t._conn.execute("UPDATE tool_events SET args_redacted = ?",      # a row older than the pattern
                    (json.dumps({"command": f"echo {FAKE_KEY} \x1b[31mred"}),))
    t._conn.commit()
    for args in ([], ["--call", "k"], ["--json"], ["--call", "k", "--json"]):
        rc, out = run(capsys, *args)
        assert rc == 0 and "echo" in out
        assert FAKE_KEY not in out and "\x1b" not in out


def test_reads_a_log_without_the_failure_columns_and_never_writes(tmp_path, monkeypatch, capsys):
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as c:
        c.execute("CREATE TABLE tool_events (id INTEGER PRIMARY KEY, ts REAL, session_id TEXT, "
                  "tool_name TEXT, args_redacted TEXT, event TEXT, call_id TEXT)")
        c.execute("INSERT INTO tool_events VALUES (1, ?, 's', 'Bash', ?, 'pre', 'x')",
                  (time.time(), '{"command":"git status"}'))
    before = db.read_bytes()
    monkeypatch.setattr(t, "_DB_PATH", db)
    rc, out = run(capsys)
    assert rc == 0 and "git status" in out and "No failure has been recorded yet" in out
    assert db.read_bytes() == before


def test_missing_log_and_unknown_call_say_so(tmp_path, monkeypatch, capsys, log):
    log("a", "true")
    assert run(capsys, "--call", "nope")[0] == 1
    monkeypatch.setattr(t, "_DB_PATH", tmp_path / "none.db")
    assert A.cmd_actions([]) == 1
    assert "cannot read" in capsys.readouterr().err
    assert not (tmp_path / "none.db").exists()


def test_the_same_call_id_in_two_sessions_is_two_calls(log, capsys):
    """Some models number their calls, so `shell_3` comes back in the next session."""
    log("shell_3", "make a", result="fail", session="s1", exit_code=2)
    log("shell_3", "make a", session="s2")
    log("shell_3", "make a", result=None, session="s3")
    assert {(r["session"], r["state"], r["exit_code"]) for r in rows(capsys)["rows"]} == {
        ("s1", "failed", 2), ("s2", "returned", None), ("s3", "unknown", None)}


def test_agy_run_command_with_command_line_is_a_shell_command(log, capsys):
    """agy rows come from harness_agy with tool_name='run_command' and redacted JSON args."""
    args = {"CommandLine": "git fetch && pytest tests/unit.py", "WaitMsBeforeAsync": 5000,
            "toolSummary": "Fetch and run tests"}
    for i in range(3):
        t.log_tool_event(f"agy-{i}", "run_command", args, event="pre", call_id=f"c{i}",
                         source="store", harness="agy", level=1)
        t.log_tool_event(f"agy-{i}", "run_command", args, event="fail" if i == 0 else "post",
                         call_id=f"c{i}", source="store", harness="agy", level=1,
                         exit_code=1 if i == 0 else 0, error_kind="exit" if i == 0 else None)
    assert A.steps_of("run_command", t.redact_args(args)) == ["git fetch", "pytest"]
    assert {r["step"] for r in rows(capsys, "--repeated")["rows"]} == {"git fetch", "pytest"}
    assert [r["call_id"] for r in rows(capsys, "--search", "pytest tests/unit.py")["rows"]] == ["c2", "c1", "c0"]
    assert {r["step"] for r in rows(capsys, "--failed")["rows"]} == {"git fetch", "pytest"}
    rc, out = run(capsys, "--call", "c0")
    assert rc == 0 and "git fetch && pytest tests/unit.py" in out and "failed (exit 1)" in out
