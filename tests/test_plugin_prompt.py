"""Exercise the actual plugin wrappers with an isolated CLI and no jq dependency."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from contextlib import closing

import pytest


PROJECT = Path(__file__).resolve().parents[1]


@pytest.fixture
def plugin(tmp_path):
    cli = tmp_path / "gaius"
    cli.write_text("""#!/usr/bin/env python3
import json, os, sys, time
from pathlib import Path
s = sys.stdin.read()
assert 'NEVER-ON-ARGV' not in str(sys.argv)
assert os.environ.get('GAIUS_HOOK_ACTIVE') == '1'
Path('called').write_text(json.dumps([sys.argv[1:], len(s), bool(os.environ.get('GAIUS_DELIVERY_ID'))]))
if os.environ.get('SLOW'):
    print("partial", flush=True)
    time.sleep(5)
print(os.environ.get('RESULT', 'MATCH'))
sys.exit(int(os.environ.get('STATUS', '0')))
""")
    cli.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path}:/usr/bin:/bin",
           "GAIUS_PROMPT_INJECT": "1", "GAIUS_TELEMETRY_DB": str(tmp_path / "events.db")}
    called = tmp_path / "called"

    def run(prompt="NEVER-ON-ARGV sample", *, source="startup", raw=None, **updates):
        event = "SessionStart" if prompt is None else "UserPromptSubmit"
        hook = PROJECT / "hooks" / ("session-start.sh" if prompt is None else "prompt-inject.sh")
        payload = {"hook_event_name": event, "source": source, "session_id": "synthetic-test-id"}
        if prompt is not None:
            payload["prompt"] = prompt
        called.unlink(missing_ok=True)
        output = subprocess.check_output(
            ["bash", hook], cwd=tmp_path, env={**env, **updates}, text=True,
            input=raw if raw is not None else json.dumps(payload), timeout=5)
        obj = json.loads(output) if output else {}
        if "hookSpecificOutput" in obj:
            assert obj["hookSpecificOutput"]["hookEventName"] == event
        return obj

    return run, called


def delivery(tmp_path):
    with closing(sqlite3.connect(tmp_path / "events.db")) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM hook_deliveries ORDER BY rowid DESC LIMIT 1").fetchone()
        assert "synthetic-test-id" not in str(dict(row))
        assert "NEVER-ON-ARGV" not in str(dict(row))
        return row


def test_full_prompt_passes_via_stdin_once(plugin, tmp_path):
    run, called = plugin
    text = 'NEVER-ON-ARGV "multi-line"\\n' + ('字' * 501)
    assert run(text)["hookSpecificOutput"]["additionalContext"] == "MATCH"
    args, n, observed = json.loads(called.read_text())
    assert "--task-stdin" in args and "--no-always-skills" in args
    assert args[args.index("--budget") + 1] == "1200"
    assert n == len(text) and observed
    row = delivery(tmp_path)
    assert row["harness"] == "claude" and row["inline_units"] == 5
    assert "--task-stdin" in run(STATUS="2", RESULT="partial")["systemMessage"]
    assert delivery(tmp_path)["status"] == "error"


def test_resume_yield_and_opt_in(plugin, tmp_path):
    run, called = plugin
    assert run(GAIUS_PROMPT_INJECT="0") == {}
    assert run(None, source="resume") == {}
    bindir = tmp_path / ".local/bin"
    bindir.mkdir(parents=True)
    for name in ("gaius-inject-session-start", "gaius-inject-prompt"):
        (bindir / name).touch(mode=0o755)
    assert run(None) == {} and run() == {}
    assert not called.exists()
    assert run(None, GAIUS_PLUGIN_HOOKS="force")
    args, n, _ = json.loads(called.read_text())
    assert n == 0 and "--task-stdin" not in args and "--no-always-skills" not in args
    assert args[args.index("--budget") + 1] == "2000"
    assert args[args.index("--skills-budget") + 1] == "1500"


@pytest.mark.parametrize("raw", ["{", "[]", '{"prompt": 5}', '{"prompt":"  "}',
                                 json.dumps({"prompt": "x" * 65537}),
                                 json.dumps({"prompt": "ok", "padding": "x" * 1048576})],
                         ids=["malformed", "array", "number", "blank", "prompt-limit", "byte-limit"])
def test_rejects_incomplete_or_malformed_inputs(plugin, raw):
    run, called = plugin
    assert run(raw=raw) == {} and not called.exists()


def test_failed_children_do_not_emit_partial_output(plugin, tmp_path):
    run, _ = plugin
    for settings, outcome in [
        ({"RESULT": "No entries meet scoring threshold for injection."}, "no_match"),
        ({"RESULT": ""}, "empty"),
        ({"STATUS": "1", "RESULT": "partial"}, "error"),
        ({"SLOW": "yes", "GAIUS_INJECT_TIMEOUT": "1"}, "timeout"),
    ]:
        assert not run(**settings)
        row = delivery(tmp_path)
        assert row["status"] == outcome and not row["context_units"]


def test_output_budget_and_attribution(plugin, tmp_path):
    run, called = plugin
    result = run(RESULT="字" * 4200, CODEX_THREAD_ID="test", GAIUS_PROMPT_BUDGET="900",
                 GAIUS_PROMPT_SKILLS_BUDGET="999999999")
    text = result["hookSpecificOutput"]["additionalContext"]
    args, _, _ = json.loads(called.read_text())
    assert args[args.index("--budget") + 1] == "900"
    assert args[args.index("--skills-budget") + 1] == "0"
    assert len(text.encode()) <= 9500 and "shortened" in text and "�" not in text
    row = delivery(tmp_path)
    assert row["harness"] == "codex" and row["clipped"]
    assert 0 < row["inline_units"] < row["selected_units"] == 4200
    assert row["context_units"] == len(text)


def test_console_entry_uses_its_own_cli_and_links_child_events(tmp_path):
    # The checkout cwd must not shadow the CLI's package in the child.
    (tmp_path / "gaius.py").write_text("raise RuntimeError('unexpected project import')")
    skills = tmp_path / "skills"
    skills.mkdir()
    (skills / "test.md").write_text("---\nname: test\ngate: always\n---\nTest orientation\n")
    env = {
        "HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "PYTHONPATH": str(PROJECT),
        "PYTHONDONTWRITEBYTECODE": "1", "GAIUS_TELEMETRY_DB": str(tmp_path / "events.db"),
        "GAIUS_CONFIG": "/dev/null", "GAIUS_SKILLS_DIR": str(skills),
        "GAIUS_MEMORY_DIR": str(tmp_path / "memory"),
        "GAIUS_DB_PATH": str(tmp_path / "facts.db"),
    }

    def run(event, *flags, **fields):
        return subprocess.check_output(
            [sys.executable, "-P", "-m", "gaius.hook_context", event, *flags],
            env=env, cwd=tmp_path, timeout=15, text=True,
            input=json.dumps({"session_id": "synthetic-test-id", "hook_event_name": event, **fields}))

    output = run("SessionStart", "--codex", source="startup")
    assert "Test orientation" in json.loads(output)["hookSpecificOutput"]["additionalContext"]
    row = delivery(tmp_path)
    assert row["harness"] == "codex" and row["status"] == "ok" and row["prompt_event_id"]
    assert not run("UserPromptSubmit", prompt="unrelated query without local matches")
    row = delivery(tmp_path)
    assert row["harness"] == "claude" and row["status"] == "no_match" and row["prompt_event_id"]
    assert not run("UserPromptSubmit", "--codex", prompt="another unrelated query")
    env["GAIUS_CONTEXT_POLICY"] = "adaptive"
    assert not run("UserPromptSubmit", prompt="adaptive claude")
    assert not run("UserPromptSubmit", "--codex", prompt="adaptive codex")
    with closing(sqlite3.connect(env["GAIUS_TELEMETRY_DB"])) as db:
        reports = db.execute("SELECT report FROM retrieval_traces ORDER BY prompt_event_id")
        assert [json.loads(r)["context_policy"] for r, in reports] == ["classic"] * 3 + ["claude", "codex"]
