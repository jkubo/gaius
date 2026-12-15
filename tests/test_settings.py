"""Fail-open user settings + gyre_default inject wiring.

settings.json is non-secret preference. Missing / invalid / non-object input
must become {}, and a falsey gyre_default must leave `gaius inject` stdout
byte-identical to the unset case.
"""
import json

import pytest

from gaius import _core
from gaius import landscape as L
from gaius.settings import (
    control_plane_harness,
    get_setting,
    load_settings,
    _reset_settings_cache,
)

INJECT_ARGV = [
    "--budget", "2000",
    "--skills-budget", "0",
    "--no-always-skills",
    "--no-semantic",
    "--format", "plain",
    "--task", "some task",
]

FORBIDDEN_POLICY_TERMS = ('grok', 'tessera', 'kub0', 'claude')


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    """Never read the operator's settings or live facts.db."""
    settings_path = tmp_path / "settings.json"
    monkeypatch.setenv("GAIUS_SETTINGS", str(settings_path))
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(L, "MEMORY_DIR", None)
    monkeypatch.setenv("GAIUS_HANDOFF_DIR", str(tmp_path / "handoffs"))
    # the operator's ~/.gaius/control_plane_policy.md may (legitimately) name vendors;
    # FORBIDDEN_POLICY_TERMS pins the OSS block only, so point the override at nothing.
    monkeypatch.setenv("GAIUS_CONTROL_PLANE_POLICY", str(tmp_path / "no-policy.md"))
    monkeypatch.delenv("TESSERA_CONTROL_PLANE", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    _reset_settings_cache()
    yield settings_path
    _reset_settings_cache()


def _inject(capsys):
    L.cmd_inject(INJECT_ARGV)
    return capsys.readouterr().out


def test_missing_file_returns_empty(isolate):
    assert not isolate.exists()
    assert load_settings() == {}
    assert get_setting("gyre_default", None) is None


def test_invalid_json_returns_empty(isolate):
    isolate.write_text("{not json")
    assert load_settings() == {}
    assert get_setting("anything", "fallback") == "fallback"


def test_control_plane_harness_detects_live_codex_session(isolate, monkeypatch):
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thread")
    assert control_plane_harness() == "codex"


def test_saved_control_plane_harness_beats_live_session(isolate, monkeypatch):
    isolate.write_text(json.dumps({"control_plane": {"harness": "grok"}}))
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thread")
    _reset_settings_cache()
    assert control_plane_harness() == "grok"


def test_ambiguous_live_harness_falls_back_to_claude(isolate, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "claude-session")
    monkeypatch.setenv("CODEX_THREAD_ID", "codex-thread")
    assert control_plane_harness() == "claude"


@pytest.mark.parametrize("body", ["[]", '"str"', "1", "null", "true"])
def test_non_object_json_returns_empty(isolate, body):
    isolate.write_text(body)
    assert load_settings() == {}


def test_cache_survives_file_write_until_reset(isolate):
    assert load_settings() == {}
    isolate.write_text(json.dumps({"k": 1}))
    assert load_settings() == {}
    _reset_settings_cache()
    assert load_settings() == {"k": 1}


def test_gaius_settings_env_override_honored(tmp_path, monkeypatch):
    custom = tmp_path / "custom-settings.json"
    custom.write_text(json.dumps({"marker": "from-env", "gyre_default": False}))
    monkeypatch.setenv("GAIUS_SETTINGS", str(custom))
    _reset_settings_cache()
    assert load_settings()["marker"] == "from-env"
    assert get_setting("marker") == "from-env"
    assert get_setting("missing", "d") == "d"


def test_gyre_default_falsey_inject_output_unchanged(isolate, capsys):
    """Absent and falsey gyre_default must produce identical stdout."""
    out_absent = _inject(capsys)
    isolate.write_text(json.dumps({"gyre_default": False}))
    _reset_settings_cache()
    out_false = _inject(capsys)
    assert out_false == out_absent
    assert "## Control plane policy" not in out_absent


def test_gyre_default_truthy_appends_policy_block(isolate, capsys):
    out_absent = _inject(capsys)
    isolate.write_text(json.dumps({"gyre_default": True}))
    _reset_settings_cache()
    out_true = _inject(capsys)
    assert "## Control plane policy" in out_true
    assert "## Control plane policy" not in out_absent
    assert out_true.startswith(out_absent)
    # The default policy is portable. Pin the entire appended block.
    assert out_true[len(out_absent):].strip() == """## Control plane policy

Prefer delegating mechanical and search work to a worker tier.
Reserve synthesis, planning, and verification for the control plane.
Treat worker output as unverified until you inspect the artifacts.
The harness's own subagent and workflow tools run on the control plane and are not the worker tier unless the deployment says otherwise."""
    assert "worker tier" in out_true
    assert "control plane" in out_true
    lowered = out_true.lower()
    for term in FORBIDDEN_POLICY_TERMS:
        assert term not in lowered
    # the line that names the harness's own fan-out as NOT the worker tier (2026-09-05)
    assert "subagent and workflow tools" in lowered


def test_control_plane_policy_override_appends_deployment_text(isolate, capsys, tmp_path, monkeypatch):
    """~/.gaius/control_plane_policy.md (or $GAIUS_CONTROL_PLANE_POLICY) is appended verbatim
    after the generic block — that is where a deployment may name its actual worker tier.
    Missing/empty file ⇒ generic block only. Falsey gyre_default ⇒ override never printed."""
    isolate.write_text(json.dumps({"gyre_default": True}))
    _reset_settings_cache()
    ov = tmp_path / "policy.md"
    monkeypatch.setenv("GAIUS_CONTROL_PLANE_POLICY", str(ov))
    base = _inject(capsys)
    assert "## Control plane policy" in base
    ov.write_text("Worker tier = fenced executors via the deployment's own CLI.\n")
    with_ov = _inject(capsys)
    assert with_ov.startswith(base)
    assert with_ov.rstrip().endswith("Worker tier = fenced executors via the deployment's own CLI.")
    ov.write_text("   \n")                       # empty ⇒ no trailing block
    assert _inject(capsys) == base
    ov.write_text("SHOULD NOT APPEAR\n")
    isolate.write_text(json.dumps({"gyre_default": False}))
    _reset_settings_cache()
    assert "SHOULD NOT APPEAR" not in _inject(capsys)


def test_facade_reexports_load_settings(isolate):
    from gaius._core import get_setting as core_get
    from gaius._core import load_settings as core_load
    isolate.write_text(json.dumps({"k": 1}))
    _reset_settings_cache()
    assert core_load() == {"k": 1}
    assert core_get("k") == 1


def test_settings_source_has_no_secret_config_path():
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / "gaius" / "settings.py"
    text = src.read_text()
    assert "config.yaml" not in text
    assert "yaml" not in text.lower()
