"""Baton author follows control_plane.harness / TESSERA_CONTROL_PLANE."""
import json
import subprocess
import tomllib

import pytest

from gaius import baton as bt
from gaius.baton import _BATON_TEMPLATE, _DEFAULT_MODEL
from gaius.settings import _reset_settings_cache


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.json"
    monkeypatch.setenv("GAIUS_SETTINGS", str(settings_path))
    monkeypatch.delenv("TESSERA_CONTROL_PLANE", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    _reset_settings_cache()
    yield settings_path
    _reset_settings_cache()


def _transcript(tmp_path):
    path = tmp_path / "session.jsonl"
    path.write_text('{"type":"user","text":"session tail for handoff"}\n')
    return str(path)


def _prompt_for(transcript):
    tail = bt._read_tail(transcript, 48000)
    return (
        "Below is the tail of a dying Claude Code session's transcript (JSONL). Write its "
        "HANDOFF STATE per the format in your system prompt so a successor can continue.\n\n"
        + tail
    )


def _capture(monkeypatch):
    captured = {"cmd": None, "which": None, "runs": 0, "kwargs": None}

    def fake_which(name):
        captured["which"] = name
        if name in ("claude", "grok", "codex"):
            return f"/fake/bin/{name}"
        return None

    def fake_run(cmd, **kwargs):
        captured["cmd"] = list(cmd)
        captured["kwargs"] = kwargs
        captured["runs"] += 1
        return subprocess.CompletedProcess(cmd, 0, stdout="BODY", stderr="")

    monkeypatch.setattr(bt.shutil, "which", fake_which)
    monkeypatch.setattr(bt.subprocess, "run", fake_run)
    return captured


def test_default_claude_argv_byte_identical(isolate, tmp_path, monkeypatch):
    captured = _capture(monkeypatch)
    transcript = _transcript(tmp_path)
    body = bt._author_body("demo", transcript, _DEFAULT_MODEL, 30, 48000)
    assert body == "BODY"
    prompt = _prompt_for(transcript)
    expected = [
        "/fake/bin/claude", "-p", "--safe-mode", "--model", _DEFAULT_MODEL,
        "--output-format", "text", "--append-system-prompt", _BATON_TEMPLATE, prompt,
    ]
    assert captured["cmd"] == expected
    assert captured["cmd"][0].endswith("claude")
    assert "--safe-mode" in captured["cmd"]
    assert "-p" in captured["cmd"]
    assert captured["which"] == "claude"
    assert "stdin" not in captured["kwargs"]


def test_env_grok_uses_grok_cli_without_safe_mode_or_default_model(
    isolate, tmp_path, monkeypatch,
):
    monkeypatch.setenv("TESSERA_CONTROL_PLANE", "grok")
    _reset_settings_cache()
    captured = _capture(monkeypatch)
    transcript = _transcript(tmp_path)
    body = bt._author_body("demo", transcript, _DEFAULT_MODEL, 30, 48000)
    assert body == "BODY"
    cmd = captured["cmd"]
    assert cmd[0].endswith("grok")
    assert "-p" in cmd
    assert "--safe-mode" not in cmd
    assert "--model" not in cmd
    assert captured["which"] == "grok"
    assert "stdin" not in captured["kwargs"]


def test_settings_grok_without_env(isolate, tmp_path, monkeypatch):
    isolate.write_text(json.dumps({"control_plane": {"harness": "grok"}}))
    _reset_settings_cache()
    captured = _capture(monkeypatch)
    transcript = _transcript(tmp_path)
    body = bt._author_body("demo", transcript, _DEFAULT_MODEL, 30, 48000)
    assert body == "BODY"
    assert captured["cmd"][0].endswith("grok")
    assert captured["which"] == "grok"


def test_env_claude_beats_settings_grok(isolate, tmp_path, monkeypatch):
    isolate.write_text(json.dumps({"control_plane": {"harness": "grok"}}))
    monkeypatch.setenv("TESSERA_CONTROL_PLANE", "claude")
    _reset_settings_cache()
    captured = _capture(monkeypatch)
    transcript = _transcript(tmp_path)
    body = bt._author_body("demo", transcript, _DEFAULT_MODEL, 30, 48000)
    assert body == "BODY"
    assert captured["cmd"][0].endswith("claude")
    assert "--safe-mode" in captured["cmd"]
    assert captured["which"] == "claude"


def test_missing_binary_returns_empty_without_run(isolate, tmp_path, monkeypatch):
    monkeypatch.setenv("TESSERA_CONTROL_PLANE", "grok")
    _reset_settings_cache()
    called = []
    monkeypatch.setattr(bt.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        bt.subprocess, "run",
        lambda *a, **k: called.append(a) or subprocess.CompletedProcess([], 0, stdout="BODY"),
    )
    transcript = _transcript(tmp_path)
    assert bt._author_body("demo", transcript, _DEFAULT_MODEL, 30, 48000) == ""
    assert called == []


def _assert_codex_instructions(cmd):
    raw = cmd[cmd.index("-c") + 1]
    parsed = tomllib.loads(raw)
    assert parsed["developer_instructions"] == _BATON_TEMPLATE
    assert "'''" not in _BATON_TEMPLATE


def test_env_codex_is_headless_readonly_hooks_off_without_claude_model(
    isolate, tmp_path, monkeypatch,
):
    monkeypatch.setenv("TESSERA_CONTROL_PLANE", "codex")
    _reset_settings_cache()
    captured = _capture(monkeypatch)
    transcript = _transcript(tmp_path)
    body = bt._author_body("demo", transcript, _DEFAULT_MODEL, 30, 48000)
    assert body == "BODY"
    prompt = _prompt_for(transcript)
    expected = [
        "/fake/bin/codex", "exec", "--sandbox", "read-only", "--disable", "hooks",
        "--ephemeral", "--ignore-rules", "--skip-git-repo-check",
        "-c", bt._codex_instructions_config(), prompt,
    ]
    assert captured["cmd"] == expected
    assert "--model" not in captured["cmd"]
    assert _DEFAULT_MODEL not in captured["cmd"]
    assert "--safe-mode" not in captured["cmd"]
    assert "--dangerously-bypass-hook-trust" not in captured["cmd"]
    assert "--ephemeral" in captured["cmd"]
    assert "--ignore-rules" in captured["cmd"]
    assert captured["which"] == "codex"
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL
    _assert_codex_instructions(captured["cmd"])


def test_settings_codex_without_env(isolate, tmp_path, monkeypatch):
    isolate.write_text(json.dumps({"control_plane": {"harness": "codex"}}))
    _reset_settings_cache()
    captured = _capture(monkeypatch)
    transcript = _transcript(tmp_path)
    body = bt._author_body("demo", transcript, _DEFAULT_MODEL, 30, 48000)
    assert body == "BODY"
    assert captured["cmd"][0].endswith("codex")
    assert captured["cmd"][1] == "exec"
    assert captured["cmd"][captured["cmd"].index("--sandbox") + 1] == "read-only"
    assert captured["cmd"][captured["cmd"].index("--disable") + 1] == "hooks"
    assert "--model" not in captured["cmd"]
    assert _DEFAULT_MODEL not in captured["cmd"]
    assert captured["which"] == "codex"
    assert captured["kwargs"]["stdin"] is subprocess.DEVNULL


def test_codex_passes_non_default_model_only(isolate, tmp_path, monkeypatch):
    monkeypatch.setenv("TESSERA_CONTROL_PLANE", "codex")
    _reset_settings_cache()
    captured = _capture(monkeypatch)
    transcript = _transcript(tmp_path)
    body = bt._author_body("demo", transcript, "gpt-6-astra", 30, 48000)
    assert body == "BODY"
    cmd = captured["cmd"]
    prompt = _prompt_for(transcript)
    assert cmd[-3:-1] == ["--model", "gpt-6-astra"]
    assert cmd[-1] == prompt
    assert _DEFAULT_MODEL not in cmd


def test_env_claude_beats_settings_codex(isolate, tmp_path, monkeypatch):
    isolate.write_text(json.dumps({"control_plane": {"harness": "codex"}}))
    monkeypatch.setenv("TESSERA_CONTROL_PLANE", "claude")
    _reset_settings_cache()
    captured = _capture(monkeypatch)
    transcript = _transcript(tmp_path)
    body = bt._author_body("demo", transcript, _DEFAULT_MODEL, 30, 48000)
    assert body == "BODY"
    assert captured["cmd"][0].endswith("claude")
    assert "--safe-mode" in captured["cmd"]
    assert "--model" in captured["cmd"]
    assert captured["which"] == "claude"
    assert "stdin" not in captured["kwargs"]


def test_unknown_harness_still_uses_claude(isolate, tmp_path, monkeypatch):
    monkeypatch.setenv("TESSERA_CONTROL_PLANE", "qwen")
    _reset_settings_cache()
    captured = _capture(monkeypatch)
    transcript = _transcript(tmp_path)
    body = bt._author_body("demo", transcript, _DEFAULT_MODEL, 30, 48000)
    assert body == "BODY"
    assert captured["which"] == "claude"
    assert "--safe-mode" in captured["cmd"]
    assert "exec" not in captured["cmd"]


def test_missing_codex_binary_returns_empty_without_run(isolate, tmp_path, monkeypatch):
    monkeypatch.setenv("TESSERA_CONTROL_PLANE", "codex")
    _reset_settings_cache()
    called = []
    monkeypatch.setattr(bt.shutil, "which", lambda name: None)
    monkeypatch.setattr(
        bt.subprocess, "run",
        lambda *a, **k: called.append(a) or subprocess.CompletedProcess([], 0, stdout="BODY"),
    )
    transcript = _transcript(tmp_path)
    assert bt._author_body("demo", transcript, _DEFAULT_MODEL, 30, 48000) == ""
    assert called == []
