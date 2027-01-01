"""End-to-end OSS hook and init parity tests across all five supported harnesses."""

import io
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from unittest.mock import Mock

import pytest

from gaius import _core, hook_context, hook_observer
from gaius.harness_names import HARNESSES

AGY_SID = "7b3f3e61-82bc-451c-86e3-2a743c58038b"
OC_SID = "ses_0123456789abcdef0123456789"


@pytest.fixture
def env_box(tmp_path, monkeypatch):
    db = tmp_path / "events.db"
    monkeypatch.setattr(os, "environ", {
        "HOME": str(tmp_path),
        "PATH": str(tmp_path),
        "GAIUS_TELEMETRY_DB": str(db),
    })
    return tmp_path, db


def _deliveries(db_path):
    with closing(sqlite3.connect(db_path)) as db:
        db.row_factory = sqlite3.Row
        return [dict(r) for r in db.execute("SELECT * FROM hook_deliveries ORDER BY rowid")]


def _run_hook(monkeypatch, capsys, payload, *argv):
    raw = json.dumps(payload).encode()
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))
    assert hook_context.main(list(argv)) == 0
    out = capsys.readouterr()
    assert not out.err
    return json.loads(out.out) if out.out.strip() else {}


@pytest.mark.parametrize("payload,env,expected", [
    ({"conversationId": AGY_SID, "lastUserInput": "hi"}, {}, "agy"),
    ({"session_id": AGY_SID, "transcriptPath": "/h/.gemini/antigravity-cli/brain/x/transcript.jsonl"}, {}, "agy"),
    ({"session_id": AGY_SID}, {"ANTIGRAVITY_CONVERSATION_ID": AGY_SID}, "agy"),
    ({"session_id": OC_SID}, {}, "opencode"),
    ({"session_id": "custom"}, {"OPENCODE_SESSION_ID": "custom"}, "opencode"),
    ({"sessionId": "g-1", "toolName": "bash"}, {}, "grok"),
])
def test_harness_of_recognizes_all_five_harnesses(payload, env, expected):
    assert hook_observer.harness_of(payload, env) == expected


def test_agy_hook_emits_inject_steps_enforces_scope_and_skips_subagents(env_box, monkeypatch, capsys):
    home, db = env_box
    work = home / "work"
    work.mkdir()
    calls = []

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if "agy-scope" in cmd:
            return subprocess.CompletedProcess(cmd, 0, b"")
        return subprocess.CompletedProcess(cmd, 0, b"AGY CONTEXT")

    monkeypatch.setattr(subprocess, "run", fake_run)

    # 1. Sub-agent is skipped before any scope/inject call
    out = _run_hook(monkeypatch, capsys, {
        "conversationId": "sub-1",
        "rootConversationId": AGY_SID,
        "cwd": str(work),
        "lastUserInput": "check logs",
    }, "PreInvocation", "--harness", "agy")
    assert out == {} and not calls

    # 2. Non-first invocation (invocationNum > 0) is skipped
    out = _run_hook(monkeypatch, capsys, {
        "conversationId": AGY_SID,
        "rootConversationId": AGY_SID,
        "cwd": str(work),
        "invocationNum": 2,
        "lastUserInput": "check logs",
    }, "PreInvocation", "--harness", "agy")
    assert out == {} and not calls

    # 3. Non-user turn (transcript ends on PLANNER_RESPONSE) is skipped
    tr = home / "transcript.jsonl"
    tr.write_text(json.dumps({"type": "USER_INPUT"}) + "\n" + json.dumps({"type": "PLANNER_RESPONSE"}) + "\n")
    out = _run_hook(monkeypatch, capsys, {
        "conversationId": AGY_SID,
        "rootConversationId": AGY_SID,
        "cwd": str(work),
        "transcriptPath": str(tr),
        "lastUserInput": "check logs",
    }, "PreInvocation", "--harness", "agy")
    assert out == {} and not calls

    # 4. Human-typed PreInvocation runs agy-scope then inject, emits injectSteps
    tr.write_text(json.dumps({"type": "PLANNER_RESPONSE"}) + "\n" + json.dumps({"type": "USER_INPUT"}) + "\n")
    out = _run_hook(monkeypatch, capsys, {
        "conversationId": AGY_SID,
        "rootConversationId": AGY_SID,
        "cwd": str(work),
        "workspacePaths": [str(work)],
        "transcriptPath": str(tr),
        "invocationNum": 0,
        "lastUserInput": "check queue retries",
    }, "PreInvocation", "--harness", "agy")
    assert out == {"injectSteps": [{"systemMessage": {"systemMessage": "AGY CONTEXT"}}]}
    assert len(calls) == 2
    assert "agy-scope" in calls[0][0]
    assert "inject" in calls[1][0]
    assert calls[1][1]["input"] == b"check queue retries"
    assert calls[1][1]["env"]["GAIUS_HOOK_HARNESS"] == "agy"
    rows = _deliveries(db)
    assert rows[-1]["harness"] == "agy" and rows[-1]["event"] == "UserPromptSubmit" and rows[-1]["status"] == "ok"


def test_agy_and_opencode_scope_checks_fail_closed(env_box, monkeypatch, capsys):
    home, db = env_box
    work = home / "private"
    work.mkdir()
    inject_called = []

    def fake_run(cmd, **kwargs):
        if "agy-scope" in cmd or "opencode-scope" in cmd:
            return subprocess.CompletedProcess(cmd, 3, b"")
        inject_called.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"SHOULD NOT SEND")

    monkeypatch.setattr(subprocess, "run", fake_run)

    assert _run_hook(monkeypatch, capsys, {
        "conversationId": AGY_SID,
        "cwd": str(work),
        "lastUserInput": "secret prompt",
    }, "PreInvocation", "--harness", "agy") == {}
    assert _run_hook(monkeypatch, capsys, {
        "hook_event_name": "UserPromptSubmit",
        "session_id": OC_SID,
        "cwd": str(work),
        "prompt": "secret prompt",
    }, "UserPromptSubmit", "--harness", "opencode") == {}
    assert not inject_called
    assert [r["status"] for r in _deliveries(db)] == ["no_match", "no_match"]


def test_opencode_and_grok_hooks_deliver_and_respect_kill_switches(env_box, monkeypatch, capsys):
    home, db = env_box
    child = Mock(side_effect=lambda cmd, **kw: subprocess.CompletedProcess(
        cmd, 0, b"" if "opencode-scope" in cmd else b"HARNESS MATCH",
    ))
    monkeypatch.setattr(subprocess, "run", child)

    out_oc = _run_hook(monkeypatch, capsys, {
        "hook_event_name": "UserPromptSubmit",
        "session_id": OC_SID,
        "prompt": "investigate pool leak",
    }, "UserPromptSubmit", "--harness", "opencode")
    assert out_oc["hookSpecificOutput"]["additionalContext"] == "HARNESS MATCH"

    out_grok = _run_hook(monkeypatch, capsys, {
        "hook_event_name": "UserPromptSubmit",
        "sessionId": "grok-123",
        "prompt": "investigate pool leak",
    }, "UserPromptSubmit", "--harness", "grok")
    assert out_grok["hookSpecificOutput"]["additionalContext"] == "HARNESS MATCH"

    # Kill switches suppress injection without calling subprocess
    (home / ".gaius").mkdir(exist_ok=True)
    for harness, flag in [("opencode", "opencode-inject-disabled"), ("grok", "grok-inject-disabled"), ("agy", "agy-inject-disabled")]:
        (home / ".gaius" / flag).touch()
    before = child.call_count
    assert _run_hook(monkeypatch, capsys, {"session_id": OC_SID, "prompt": "x"}, "UserPromptSubmit", "--harness", "opencode") == {}
    assert _run_hook(monkeypatch, capsys, {"sessionId": "g-2", "prompt": "x"}, "UserPromptSubmit", "--harness", "grok") == {}
    assert _run_hook(monkeypatch, capsys, {"conversationId": AGY_SID, "lastUserInput": "x"}, "PreInvocation", "--harness", "agy") == {}
    assert child.call_count == before


@pytest.mark.parametrize("backend", list(HARNESSES))
def test_init_supports_all_five_harnesses_non_interactively(tmp_path, monkeypatch, capsys, backend):
    monkeypatch.setenv("HOME", str(tmp_path))
    _core.cmd_init(["--backend", backend, "--yes"])
    cfg = (tmp_path / ".gaius" / "config.yaml").read_text()
    assert f"backend: {backend}" in cfg
    if backend in ("opencode", "agy"):
        assert "exclude_dirs:" in cfg and f"{backend}: []" in cfg
    out = capsys.readouterr().out
    assert "Config written to" in out
