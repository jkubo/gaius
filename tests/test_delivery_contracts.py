"""Exercise the public adapter and its SQLite observer without a corpus or CLI."""

import hashlib
import io
import json
import os
import runpy
import sqlite3
import subprocess
import sys
from contextlib import closing
from unittest.mock import Mock

import pytest

from gaius import hook_context, hook_observer


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    db = tmp_path / "events.db"
    monkeypatch.setattr(os, "environ", {
        "HOME": str(tmp_path), "PATH": str(tmp_path), "GAIUS_TELEMETRY_DB": str(db),
    })
    return db


@pytest.fixture
def adapter(db_path, monkeypatch, capsys):
    child = Mock(return_value=subprocess.CompletedProcess([], 0, b"MATCH"))
    monkeypatch.setattr(subprocess, "run", child)

    def invoke(payload, *flags, event="UserPromptSubmit"):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
        assert hook_context.main([event, *flags]) == 0
        output = capsys.readouterr()
        assert not output.err
        return json.loads(output.out) if output.out else {}

    return invoke, child, db_path


def delivery(path):
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        row, = db.execute("SELECT * FROM hook_deliveries")
        return row


def test_script_delivers_even_with_unencodable_optional_session_id(adapter, monkeypatch, capsys):
    _, child, db = adapter
    raw = b'{"prompt":"healthy query","session_id":"\\ud800"}'
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    monkeypatch.setattr(sys, "argv", [hook_context.__file__, "UserPromptSubmit", "--codex"])
    with pytest.raises(SystemExit) as exit_info:
        runpy.run_path(hook_context.__file__, run_name="__main__")
    assert exit_info.value.code == 0
    assert child.call_args.kwargs["input"] == b"healthy query"
    output = json.loads(capsys.readouterr().out)
    assert output["hookSpecificOutput"]["additionalContext"] == "MATCH"
    row = delivery(db)
    assert row["session_hash"] is None and row["harness"] == "codex" and row["status"] == "ok"


@pytest.mark.parametrize("env,expected", [
    ({"GAIUS_HOOK_HARNESS": "codex"}, "codex"),
    ({"CODEX_SESSION_ID": "example"}, "codex"),
    ({"GAIUS_HOOK_HARNESS": "claude", "CODEX_THREAD_ID": "example"}, "claude"),
])
def test_adapter_routes_policy_and_observer_together(adapter, monkeypatch, env, expected):
    invoke, child, db = adapter
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    invoke({"prompt": "synthetic task"})
    assert child.call_args.kwargs["env"]["GAIUS_HOOK_HARNESS"] == delivery(db)["harness"] == expected


def test_adaptive_overflow_omits_mined_block_and_keeps_curated_context(adapter, monkeypatch):
    invoke, child, db = adapter
    block = "## Memory Context\nCurated\n\n## Retrieved Corpus Notes\nfirst control\n" + "字" * 3500
    child.return_value.stdout = block.encode()
    monkeypatch.setenv("GAIUS_CONTEXT_POLICY", "adaptive")
    reply = invoke({"prompt": "controls=first,second", "turn_id": "turn"})
    text = reply["hookSpecificOutput"]["additionalContext"]
    assert "Curated" in text and "shortened" in text and "first control" not in text
    assert delivery(db)["clipped"]
    monkeypatch.setenv("GAIUS_CODEX_CONTEXT_POLICY", "classic")
    reply = invoke({"prompt": "controls=first,second", "turn_id": "next"})
    assert "first control" in reply["hookSpecificOutput"]["additionalContext"]


def test_full_prompt_boundary_and_clipped_delivery(adapter, monkeypatch):
    invoke, child, db = adapter
    monkeypatch.setenv("GAIUS_PROMPT_BUDGET", "2500")
    monkeypatch.setenv("GAIUS_PROMPT_SKILLS_BUDGET", "2501")
    monkeypatch.setenv("GAIUS_INJECT_TIMEOUT", "9")
    prompt = "字" * 65535 + "\n"
    result = "📚\n" + "x" * 9600
    child.return_value.stdout = result.encode()
    output = invoke({"prompt": prompt, "session_id": "example", "turn_id": "turn"})
    context = output["hookSpecificOutput"]["additionalContext"]
    assert context.startswith("📚\n\n[Gaius shortened")
    args, kwargs = child.call_args
    assert args[0] == [sys.executable, "-P", "-m", "gaius", "inject", "--format", "plain",
                       "--budget", "2500", "--skills-budget", "0", "--task-stdin",
                       "--no-always-skills"]
    assert kwargs["input"] == prompt.encode() and kwargs["timeout"] == 8
    row = delivery(db)
    assert kwargs["env"]["GAIUS_DELIVERY_ID"] == row["id"]
    assert kwargs["env"]["GAIUS_HOOK_ACTIVE"] == "1"
    assert kwargs["env"]["GAIUS_HOOK_HARNESS"] == "codex"
    assert row["session_hash"] == hashlib.sha256(b"example").hexdigest()[:24]
    assert row["harness"] == "codex" and row["status"] == "ok" and row["clipped"]
    assert row["selected_units"] == 9603 and row["inline_units"] == 2
    assert row["context_units"] == len(context.encode("utf-16-le")) // 2


def test_single_line_byte_limit_does_not_split_unicode():
    exact = "📚" * 2375
    assert hook_context._fit(exact) == (exact, 4750, False)
    context, inline, clipped = hook_context._fit(exact + "x")
    assert clipped and len(context.encode()) <= 9500
    assert context.splitlines()[0] == "📚" * (inline // 2)


@pytest.mark.parametrize("payload", [
    b"{", [], {"hook_event_name": "SessionStart", "prompt": "text"},
    {"prompt": "abc\x00def"}, {"prompt": "x" * 65537},
    {"prompt": "text", "extra": "x" * 1048576},
], ids=["malformed", "array", "wrong-event", "nul", "too-long", "oversize-envelope"])
def test_invalid_input_never_starts_delivery(adapter, payload):
    invoke, child, db = adapter
    assert invoke(payload) == {}
    child.assert_not_called()
    assert not db.exists()


def test_plugin_fallback_is_startup_only(adapter, monkeypatch, tmp_path):
    invoke, child, db = adapter
    (tmp_path / "uvx").touch(mode=0o755)
    flags = ("--plugin", "--uvx", "example==1")
    assert invoke({"prompt": "text"}, *flags) == {}
    assert invoke({"source": "resume"}, *flags, event="SessionStart") == {}
    assert not db.exists()
    monkeypatch.setenv("GAIUS_PROMPT_INJECT", "1")
    assert "systemMessage" in invoke({"prompt": "text"}, *flags)
    child.assert_not_called()
    assert delivery(db)["status"] == "unavailable"
    output = invoke({}, *flags, event="SessionStart")
    assert output["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    command = child.call_args.args[0]
    assert command[:4] == ["uvx", "--from", "example==1", "gaius"]
    assert "--task-stdin" not in command and child.call_args.kwargs["input"] == b""


def test_plugin_yields_to_standalone_unless_forced(adapter, monkeypatch, tmp_path):
    invoke, child, db = adapter
    local = tmp_path / ".local/bin"
    local.mkdir(parents=True)
    (local / "gaius").touch(mode=0o755)
    (local / "gaius-inject-session-start").touch(mode=0o755)
    assert invoke({}, "--plugin", event="SessionStart") == {}
    assert not db.exists()
    monkeypatch.setenv("GAIUS_PLUGIN_HOOKS", "force")
    invoke({}, "--plugin", event="SessionStart")
    assert child.call_args.args[0][0] == str(local / "gaius")


@pytest.mark.parametrize("outcome,status,code", [
    (subprocess.TimeoutExpired("inject", 8, output=b"partial"), "timeout", 124),
    (FileNotFoundError(), "unavailable", 127),
    (subprocess.CompletedProcess([], 124, b"partial"), "timeout", 124),
    (subprocess.CompletedProcess([], 2, b"partial"), "error", 2),
    (subprocess.CompletedProcess([], 0, b"\xff"), "error", None),
    (subprocess.CompletedProcess([], 0, b"  "), "empty", 0),
])
def test_failed_delivery_never_publishes_partial_context(adapter, outcome, status, code):
    invoke, child, db = adapter
    child.side_effect = [outcome]
    output = invoke({"prompt": "query"})
    if code == 2:
        assert set(output) == {"systemMessage"} and "partial" not in output["systemMessage"]
    else:
        assert output == {}
    row = delivery(db)
    assert row["status"] == status and row["exit_code"] == code
    assert row["context_units"] == row["selected_units"] == row["inline_units"] == 0


@pytest.mark.parametrize("tail", ["unrelated detail", "## Control plane policy\nCheck sources"])
def test_no_match_counts_only_independent_policy_as_context(adapter, tail):
    invoke, child, db = adapter
    child.return_value.stdout = f"No corpus entries available.\n\n{tail}".encode()
    output = invoke({"prompt": "query"})
    expected = tail if tail.startswith("##") else ""
    assert output.get("hookSpecificOutput", {}).get("additionalContext", "") == expected
    row = delivery(db)
    assert row["status"] == "no_match" and row["context_units"] == len(expected)
    assert row["selected_units"] == row["inline_units"] == 0


def test_observer_failure_never_suppresses_delivery(adapter):
    invoke, child, db = adapter
    db.mkdir()
    assert invoke({"prompt": "query"})["hookSpecificOutput"]["additionalContext"] == "MATCH"
    assert child.call_args.kwargs["env"]["GAIUS_DELIVERY_ID"] == ""


def test_observer_keeps_first_finish(db_path):
    attempt = hook_observer.begin("SessionStart", "claude")
    hook_observer.finish(attempt, "ok", 0, 2, 2, "📚", verified=True)
    hook_observer.finish(attempt, "timeout", 124)
    row = delivery(db_path)
    assert row["status"] == "ok" and row["verification_inline"] and row["context_units"] == 2


def test_memory_only_observer_does_not_touch_disk(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GAIUS_TELEMETRY_DB", ":memory:")
    attempt = hook_observer.begin("SessionStart", "claude")
    assert attempt
    # A fresh connection has no table. Losing telemetry must remain advisory.
    hook_observer.finish(attempt, "ok", 0)
    assert not list(tmp_path.iterdir())


def test_telemetry_without_no_follow_fails_closed(db_path, monkeypatch):
    monkeypatch.delattr(os, "O_NOFOLLOW", raising=False)
    assert hook_observer.begin("SessionStart", "claude") == ""
    assert not db_path.exists()


@pytest.mark.parametrize("suffix", ["", "-wal"])
def test_only_a_disappearing_sidecar_is_optional(db_path, monkeypatch, suffix):
    name = db_path.name + suffix
    path = db_path.with_name(name)
    path.touch()
    path.chmod(0o644)
    real_open = os.open

    def simulate_removal(file, *args, **kwargs):
        if file == name:
            raise FileNotFoundError(name)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(os, "open", simulate_removal)
    if suffix:
        hook_observer.prepare_telemetry_db(db_path)
        assert db_path.exists()
    else:
        with pytest.raises(FileNotFoundError):
            hook_observer.prepare_telemetry_db(db_path)
