"""Loopback settings editor: token gate, atomic save, unknown-key preserve.

Handler tests drive SettingsHandler through a fake request object so nothing
binds a TCP port. Isolation is GAIUS_SETTINGS + a throwaway HOME.
"""
import argparse
import json
import os
import re
import socket
import stat
import struct
import sys
import threading
from urllib.parse import urlencode

import pytest
from pathlib import Path

from gaius.settings import _reset_settings_cache, load_settings
from gaius import model_catalog, ui

TOKEN = "test-token-value-aaabbbcccdddeee"

FORBIDDEN_TERMS = (
    "kub0",
)


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    settings_path = tmp_path / "settings.json"
    home = tmp_path / "home"
    home.mkdir()
    token_file = tmp_path / "ui-token"
    monkeypatch.setenv("GAIUS_SETTINGS", str(settings_path))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GAIUS_UI_TOKEN_FILE", str(token_file))
    ui.SettingsHandler.auth_token = TOKEN
    _reset_settings_cache()
    yield settings_path
    _reset_settings_cache()
    ui.SettingsHandler.auth_token = ""
    ui.SettingsHandler.proxy_secret = ""
    ui.SettingsHandler.sso_allow = frozenset()


def _grok_entry(slug, name, **extra):
    # The real cache keeps credentials beside each model; they must never surface.
    return {
        "info": {"id": slug, "name": name, "hidden": False,
                 "base_url": "https://secret.example/v1", **extra},
        "api_key": "sk-secret-must-not-leak",
        "env_key": "super-secret-key-value",
    }


def _write_grok_cache(home):
    home.mkdir(parents=True, exist_ok=True)
    models = {
        "grok-4.7": _grok_entry("grok-4.7", "Grok 4.7"),
        "grok-4.7-build-fast": _grok_entry("grok-4.7-build-fast", "Grok 4.7 Fast"),
        "grok-4.6": _grok_entry("grok-4.6", "Grok 4.6"),
        "grok-4.5": _grok_entry("grok-4.5", "Grok 4.5"),
    }
    (home / "models_cache.json").write_text(json.dumps({"models": models}), encoding="utf-8")


def _write_codex_cache(home):
    home.mkdir(parents=True, exist_ok=True)
    models = [
        {"slug": "gpt-6.1-sol", "display_name": "GPT-6.1-Sol", "visibility": "list"},
        {"slug": "gpt-5.6-sol", "display_name": "GPT-5.6-Sol", "visibility": "list"},
        {"slug": "gpt-5.5", "display_name": "GPT-5.5", "visibility": "hide"},
    ]
    (home / "models_cache.json").write_text(json.dumps({"models": models}), encoding="utf-8")


_CLAUDE_TABLE = (
    b'\x00{id:"claude-opus-5-5",family:"opus",display_name:"Opus 5.5",knowledge_cutoff:"x"},'
    b'{id:"claude-opus-4-8",family:"opus",display_name:"Opus 4.8"},'
    b'{id:"claude-fable-5-1",family:"fable",display_name:"Fable 5.1"},'
    b'{id:"claude-mythos-5-1",family:"mythos",display_name:"Mythos 5.1"},'
    b'{id:"claude-3-5-haiku",family:"haiku",display_name:"Haiku 3.5"}\x00'
)


@pytest.fixture(autouse=True)
def vendor_catalogs(isolate, tmp_path, monkeypatch):
    """Vendor catalogs under the throwaway HOME; no real CLI is ever started."""
    home = tmp_path / "home"
    _write_grok_cache(home / ".grok")
    _write_codex_cache(home / ".codex")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake_claude = bindir / "claude"
    fake_claude.write_bytes(_CLAUDE_TABLE)
    fake_claude.chmod(0o755)
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.delenv("GROK_HOME", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    if ui._find_harness_py() is None:
        # Exercise the optional registry contract on standalone installs too.
        # Explicit fallback tests replace this finder and check missing, empty
        # and broken registries independently.
        registry = tmp_path / "fixture_adapters.py"
        registry.write_text(
            "import os, tomllib\n"
            "from pathlib import Path\n"
            "class Claude:\n    binary = 'claude'\n"
            "class OpenCode:\n    only_models = {'local-a': 'Local A', 'local-b': 'Local B'}\n"
            "_ADAPTERS = {'grok': object, 'codex': object, 'claude': Claude, 'opencode': OpenCode}\n"
            "def custom_model_names():\n"
            "    path = Path(os.environ.get('GROK_HOME', '.')) / 'config.toml'\n"
            "    return list(tomllib.loads(path.read_text()).get('model', {})) if path.is_file() else []\n",
            encoding="utf-8",
        )
        _fresh_harness(monkeypatch, finder=lambda: registry)
    spawned = []
    monkeypatch.setattr(model_catalog, "_spawn", spawned.append)
    model_catalog._MEMO.clear()
    model_catalog._ATTEMPTED.clear()
    ui._logged_catalog_problems.clear()
    yield spawned
    model_catalog._MEMO.clear()
    model_catalog._ATTEMPTED.clear()


def _http(method, path, body=None, headers=None):
    headers = dict(headers or {})
    payload = b""
    if body is not None:
        payload = body.encode("utf-8") if isinstance(body, str) else body
        headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        headers.setdefault("Content-Length", str(len(payload)))
    headers.setdefault("Host", "127.0.0.1")
    lines = [f"{method} {path} HTTP/1.0"]
    for key, value in headers.items():
        lines.append(f"{key}: {value}")
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + payload


def _split(raw: bytes):
    head, sep, body = raw.partition(b"\r\n\r\n")
    assert sep, f"no header terminator in {raw!r}"
    status_line, *rest = head.decode("iso-8859-1").split("\r\n")
    code = int(status_line.split(" ", 2)[1])
    hdrs = {}
    for line in rest:
        if ":" in line:
            key, value = line.split(":", 1)
            hdrs[key.lower()] = value.strip()
    return code, hdrs, body


def _call(method, path, body=None, token=TOKEN, headers=None):
    return _split(ui.dispatch(_http(method, path, body=body, headers=headers), token))


def test_correct_token_accepted(isolate):
    isolate.write_text(json.dumps({"gyre_default": True}))
    _reset_settings_cache()
    code, hdrs, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    assert "text/html" in hdrs.get("content-type", "")
    text = body.decode("utf-8")
    assert "gyre_default" in text
    assert "<form" in text.lower()
    assert "checked" in text


def test_missing_token_forbidden(isolate):
    code, _, body = _call("GET", "/")
    assert code == 403
    assert b"Forbidden" in body


def test_wrong_token_forbidden(isolate):
    code, _, body = _call("GET", "/?token=nope")
    assert code == 403
    assert b"Forbidden" in body


def test_save_round_trips_value(isolate):
    isolate.write_text(json.dumps({"gyre_default": False}))
    _reset_settings_cache()
    code, hdrs, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"gyre_default": "true", "token": TOKEN}),
    )
    assert code == 303
    assert "token=" in hdrs.get("location", "")
    _reset_settings_cache()
    assert load_settings()["gyre_default"] is True
    text = json.loads(isolate.read_text())
    assert text["gyre_default"] is True


def test_save_preserves_unknown_key(isolate):
    isolate.write_text(json.dumps({
        "gyre_default": False,
        "custom_flag": 7,
        "nested": {"a": 1},
    }))
    _reset_settings_cache()
    code, _, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"gyre_default": "true", "token": TOKEN}),
    )
    assert code == 303
    _reset_settings_cache()
    data = load_settings()
    assert data["gyre_default"] is True
    assert data["custom_flag"] == 7
    assert data["nested"] == {"a": 1}


def test_save_leaves_no_temp_file(isolate):
    isolate.write_text(json.dumps({"gyre_default": False}))
    _reset_settings_cache()
    parent = isolate.parent
    code, _, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"gyre_default": "true", "token": TOKEN}),
    )
    assert code == 303
    leftovers = [
        p for p in parent.iterdir()
        if p.suffix == ".tmp" or p.name.startswith(".settings-")
    ]
    assert leftovers == []
    assert isolate.exists()
    assert json.loads(isolate.read_text())["gyre_default"] is True


def test_wrong_token_save_does_not_write(isolate):
    isolate.write_text(json.dumps({"gyre_default": False, "keep": 1}))
    _reset_settings_cache()
    code, _, _ = _call(
        "POST",
        "/save?token=wrong",
        body=urlencode({"gyre_default": "true"}),
    )
    assert code == 403
    assert json.loads(isolate.read_text()) == {"gyre_default": False, "keep": 1}


def test_unknown_method_without_token_forbidden(isolate):
    code, _, _ = _call("PUT", "/")
    assert code == 403


def test_get_shows_unknown_keys(isolate):
    isolate.write_text(json.dumps({"gyre_default": False, "custom_flag": 7}))
    _reset_settings_cache()
    code, _, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    text = body.decode("utf-8")
    assert "custom_flag" in text
    assert "u:custom_flag" in text


def test_commands_registers_ui():
    from gaius._core import COMMANDS
    assert COMMANDS["ui"] is ui.cmd_ui


def test_help_has_port_not_bind_all(capsys):
    with pytest.raises(SystemExit) as exc:
        ui.cmd_ui(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--port" in out
    assert "--host" not in out
    assert "0.0.0.0" not in out


def test_help_lists_token_flags(capsys):
    with pytest.raises(SystemExit) as exc:
        ui.cmd_ui(["--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert "--rotate-token" in out
    assert "--ephemeral" in out
    assert "--token-file" in out
    assert "0600" in out
    assert "auth" in out.lower()


def test_rotate_token_and_ephemeral_error(capsys, monkeypatch):
    class Boom:
        def __init__(self, *args, **kwargs):
            raise AssertionError("must not bind")

    monkeypatch.setattr(ui, "HTTPServer", Boom)
    with pytest.raises(SystemExit) as exc:
        ui.cmd_ui(["--rotate-token", "--ephemeral"])
    assert exc.value.code == 2
    err = capsys.readouterr().err
    assert "--rotate-token" in err or "--ephemeral" in err


def test_cmd_ui_prints_url_and_binds_loopback(monkeypatch, capsys):
    bound = {}

    class FakeServer:
        def __init__(self, addr, handler):
            bound["addr"] = addr
            bound["handler"] = handler
            bound["token_at_bind"] = handler.auth_token
            self.server_address = addr

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            bound["closed"] = True

    monkeypatch.setattr(ui, "HTTPServer", FakeServer)
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    rc = ui.cmd_ui(["--port", "9999"])
    assert rc == 0
    out = capsys.readouterr().out.strip()
    assert out.startswith("http://127.0.0.1:9999/?token=")
    token = out.split("token=", 1)[1]
    assert token
    assert bound["addr"] == ("127.0.0.1", 9999)
    assert bound["token_at_bind"] == token
    assert bound["closed"] is True


def test_cmd_ui_journald_redacts_token(monkeypatch, capsys):
    bound = {}

    class FakeServer:
        def __init__(self, addr, handler):
            bound["addr"] = addr
            bound["handler"] = handler
            bound["token_at_bind"] = handler.auth_token
            self.server_address = addr

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            bound["closed"] = True

    monkeypatch.setattr(ui, "HTTPServer", FakeServer)
    monkeypatch.setenv("INVOCATION_ID", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    rc = ui.cmd_ui(["--port", "9999"])
    assert rc == 0
    captured = capsys.readouterr()
    out = captured.out.strip()
    token = bound["token_at_bind"]
    assert token
    assert out.startswith("http://127.0.0.1:9999/")
    assert "9999" in out
    assert "redacted" in out.lower()
    assert token not in out
    assert token not in captured.err
    assert bound["addr"] == ("127.0.0.1", 9999)
    assert bound["closed"] is True


def test_cmd_ui_journald_ephemeral_refuses_before_bind(monkeypatch, capsys):
    class Boom:
        def __init__(self, *args, **kwargs):
            raise AssertionError("must not bind")

    monkeypatch.setattr(ui, "HTTPServer", Boom)
    monkeypatch.setenv("INVOCATION_ID", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa")
    rc = ui.cmd_ui(["--ephemeral"])
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ephemeral" in captured.err.lower()


def test_resolve_ui_token_creates_0600_file(tmp_path):
    path = tmp_path / "tok"
    token = ui.resolve_ui_token(path)
    assert path.is_file()
    assert not path.is_symlink()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text(encoding="utf-8").strip() == token
    assert re.fullmatch(r"[A-Za-z0-9_-]{32,}", token)


def test_resolve_ui_token_reuses_unchanged_file(tmp_path):
    path = tmp_path / "tok"
    first = ui.resolve_ui_token(path)
    before = path.read_bytes()
    st_before = path.stat()
    second = ui.resolve_ui_token(path)
    assert second == first
    assert path.read_bytes() == before
    assert path.stat().st_mtime_ns == st_before.st_mtime_ns
    assert path.stat().st_ino == st_before.st_ino
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_resolve_ui_token_rotate_replaces(tmp_path):
    path = tmp_path / "tok"
    first = ui.resolve_ui_token(path)
    rotated = ui.resolve_ui_token(path, rotate=True)
    assert rotated != first
    assert path.read_text(encoding="utf-8").strip() == rotated
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert re.fullmatch(r"[A-Za-z0-9_-]{32,}", rotated)


def test_resolve_ui_token_ephemeral_writes_nothing(tmp_path):
    path = tmp_path / "tok"
    env_path = tmp_path / "ui-token"
    assert not path.exists()
    token = ui.resolve_ui_token(path, ephemeral=True)
    assert re.fullmatch(r"[A-Za-z0-9_-]{32,}", token)
    assert not path.exists()
    assert not env_path.exists()


def test_resolve_ui_token_rejects_group_other_mode(tmp_path):
    path = tmp_path / "tok"
    path.write_text("A" * 43 + "\n", encoding="utf-8")
    os.chmod(path, 0o644)
    with pytest.raises(ui.UiTokenError, match="rotate-token"):
        ui.resolve_ui_token(path)
    assert path.read_text(encoding="utf-8").startswith("A" * 43)


def test_resolve_ui_token_rejects_symlink(tmp_path):
    real = tmp_path / "real"
    real.write_text("A" * 43 + "\n", encoding="utf-8")
    os.chmod(real, 0o600)
    path = tmp_path / "tok"
    path.symlink_to(real)
    with pytest.raises(ui.UiTokenError, match="symlink"):
        ui.resolve_ui_token(path)
    assert path.is_symlink()
    assert real.read_text(encoding="utf-8").startswith("A" * 43)


def test_resolve_ui_token_rejects_malformed(tmp_path):
    path = tmp_path / "tok"
    path.write_text("not a token\n", encoding="utf-8")
    os.chmod(path, 0o600)
    with pytest.raises(ui.UiTokenError, match="rotate-token"):
        ui.resolve_ui_token(path)


def test_cmd_ui_bad_token_file_returns_2_without_bind(tmp_path, monkeypatch, capsys):
    path = tmp_path / "tok"
    path.write_text("short\n", encoding="utf-8")
    os.chmod(path, 0o600)

    class Boom:
        def __init__(self, *args, **kwargs):
            raise AssertionError("must not bind")

    monkeypatch.setattr(ui, "HTTPServer", Boom)
    rc = ui.cmd_ui(["--token-file", str(path), "--port", "0"])
    assert rc == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "gaius ui:" in captured.err
    assert "rotate-token" in captured.err


def test_source_constraints():
    from pathlib import Path
    src = Path(__file__).resolve().parents[1] / "gaius" / "ui.py"
    text = src.read_text()
    assert "config.yaml" not in text
    assert "yaml" not in text.lower()
    assert "0.0.0.0" not in text
    assert "--host" not in text
    lowered = text.lower()
    for term in FORBIDDEN_TERMS:
        assert term not in lowered
    assert "hostname" not in lowered
    assert "127.0.0.1" in text
    assert "secrets.token_urlsafe" in text
    assert "secrets.compare_digest" in text
    assert "os.replace" in text
    assert "def cmd_ui" in text
    assert "def resolve_ui_token" in text
    keys = [spec["key"] for spec in ui.KNOWN_SETTINGS]
    assert keys == [
        "gyre_default",
        "control_plane.harness",
        "control_plane.worker_tier_guard",
        "minting.policy",
        "minting.default_ttl_hours",
        "harness.worker",
        "harness.model",
    ]
    assert ui.KNOWN_SETTINGS[0]["type"] == "boolean"
    assert ui.KNOWN_SETTINGS[1]["type"] == "enum"
    assert ui.KNOWN_SETTINGS[2]["type"] == "enum"      # control_plane.worker_tier_guard
    assert ui.KNOWN_SETTINGS[3]["type"] == "enum"      # minting.policy
    assert ui.KNOWN_SETTINGS[4]["type"] == "number"
    assert ui.KNOWN_SETTINGS[5]["type"] == "enum"
    assert ui.KNOWN_SETTINGS[6]["type"] == "string"


def test_boolean_unchecked_saves_false(isolate):
    isolate.write_text(json.dumps({"gyre_default": True}))
    _reset_settings_cache()
    code, _, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"token": TOKEN}),
    )
    assert code == 303
    _reset_settings_cache()
    assert load_settings()["gyre_default"] is False


def test_default_port_avoids_known_conflicts():
    assert ui._DEFAULT_PORT not in (8765, 8766)
    assert 1024 <= ui._DEFAULT_PORT <= 65535


def test_bind_explicit_port_in_use(capsys):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server = None
    try:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        occupied = sock.getsockname()[1]
        server = ui._bind_server(occupied, explicit=True)
        assert server is None
        captured = capsys.readouterr()
        assert f"port {occupied} is already in use" in captured.err
        assert captured.out == ""
    finally:
        sock.close()
        if server is not None:
            server.server_close()


def test_bind_default_port_in_use_falls_back(capsys):
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server = None
    try:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        occupied = sock.getsockname()[1]
        server = ui._bind_server(occupied, explicit=False)
        assert server is not None
        assert server.server_address[1] != occupied
        assert server.server_address[1] != 0
        captured = capsys.readouterr()
        assert "ephemeral" in captured.err
        assert captured.out == ""
    finally:
        sock.close()
        if server is not None:
            server.server_close()


def test_bind_free_port(capsys):
    server = None
    try:
        server = ui._bind_server(0, explicit=True)
        assert server is not None
        captured = capsys.readouterr()
        assert captured.err == ""
    finally:
        if server is not None:
            server.server_close()


def test_resolve_bind_accepts_ip_literals():
    assert ui._resolve_bind("127.0.0.1") == "127.0.0.1"
    assert ui._resolve_bind(" 192.0.2.35 ") == "192.0.2.35"
    assert ui._resolve_bind("::1") == "::1"


def test_resolve_bind_rejects_hostnames():
    for text in ("localhost", "gaius.example.org", ""):
        with pytest.raises(argparse.ArgumentTypeError):
            ui._resolve_bind(text)


def test_warn_if_exposed_loopback_silent(capsys):
    assert ui._warn_if_exposed("127.0.0.1") is False
    assert ui._warn_if_exposed("::1") is False
    captured = capsys.readouterr()
    assert captured.err == ""


def test_warn_if_exposed_non_loopback(capsys):
    assert ui._warn_if_exposed("192.0.2.35") is True
    captured = capsys.readouterr()
    assert "beyond loopback" in captured.err


def test_bind_server_host_kwarg():
    server = None
    try:
        server = ui._bind_server(0, True, host="127.0.0.2")
        assert server is not None
        assert server.server_address[0] == "127.0.0.2"
    finally:
        if server is not None:
            server.server_close()


def test_get_set_del_path():
    data = {}
    ui._set_path(data, "minting.policy", "batch")
    assert data == {"minting": {"policy": "batch"}}
    assert ui._get_path(data, "minting.policy") == "batch"
    assert ui._get_path(data, "minting.missing") is None
    assert ui._get_path(data, "nope.x") is None
    ui._set_path(data, "minting.default_ttl_hours", 12.0)
    assert data["minting"]["policy"] == "batch"
    ui._del_path(data, "minting.policy")
    assert "policy" not in data["minting"]
    assert data["minting"]["default_ttl_hours"] == 12.0
    ui._del_path(data, "minting.nope")
    ui._del_path(data, "absent.path")
    replaced = {"minting": "not-a-dict"}
    ui._set_path(replaced, "minting.policy", "per-mint")
    assert replaced == {"minting": {"policy": "per-mint"}}
    assert ui._get_path({"minting": 1}, "minting.policy") is None
    top = {"gyre_default": True}
    ui._set_path(top, "gyre_default", False)
    assert top["gyre_default"] is False
    ui._del_path(top, "gyre_default")
    assert "gyre_default" not in top


def test_render_typed_fields_and_groups(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, _, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    text = body.decode("utf-8")
    assert "name='minting.policy'" in text
    assert "<select" in text
    assert "per-mint" in text
    assert "batch" in text
    assert "name='minting.default_ttl_hours'" in text
    assert "type='number'" in text
    assert "max='168'" in text
    assert "min='0.25'" in text
    assert "name='harness.model'" in text
    assert "name='harness.worker'" in text
    assert "<select id='f-harness.worker'" in text
    assert "<select id='f-harness.model'" in text
    assert "<select id='f-control_plane.harness'" in text
    assert "pattern='^[A-Za-z0-9][A-Za-z0-9._:/-]*$'" in text
    assert "maxlength='128'" in text
    assert "<h2>Control plane</h2>" in text
    assert "<h2>Tessera minting</h2>" in text
    assert "<h2>Worker</h2>" in text


def test_render_unknown_enum_as_disabled_option():
    html = ui.render_form_fields({"minting": {"policy": "nope"}})
    assert "selected disabled" in html
    assert "nope" in html
    assert "name='minting.policy'" in html


def test_save_minting_round_trip(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, _, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({
            "token": TOKEN,
            "minting.policy": "batch",
            "minting.default_ttl_hours": "12",
        }),
    )
    assert code == 303
    _reset_settings_cache()
    data = load_settings()
    assert data["minting"] == {"policy": "batch", "default_ttl_hours": 12.0}


def test_save_preserves_minting_sibling(isolate):
    isolate.write_text(json.dumps({"minting": {"extra": 1}}))
    _reset_settings_cache()
    code, _, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({
            "token": TOKEN,
            "minting.policy": "batch",
            "minting.default_ttl_hours": "12",
        }),
    )
    assert code == 303
    _reset_settings_cache()
    data = load_settings()
    assert data["minting"]["extra"] == 1
    assert data["minting"]["policy"] == "batch"
    assert data["minting"]["default_ttl_hours"] == 12.0


def test_save_rejects_unknown_policy(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, hdrs, body = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"token": TOKEN, "minting.policy": "nope"}),
    )
    assert code == 400
    assert "text/plain" in hdrs.get("content-type", "")
    assert b"minting.policy" in body


def test_save_rejects_ttl_above_max(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, _, body = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"token": TOKEN, "minting.default_ttl_hours": "169"}),
    )
    assert code == 400
    assert b"minting.default_ttl_hours" in body


def test_save_rejects_ttl_unparseable(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, _, body = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"token": TOKEN, "minting.default_ttl_hours": "abc"}),
    )
    assert code == 400
    assert b"minting.default_ttl_hours" in body


def test_save_rejects_invalid_model(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, _, body = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"token": TOKEN, "harness.model": "-x"}),
    )
    assert code == 400
    assert b"harness.model" in body


def test_empty_model_deletes_key(isolate):
    isolate.write_text(json.dumps({"harness": {"model": "qwen38"}}))
    _reset_settings_cache()
    code, _, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"token": TOKEN, "harness.model": ""}),
    )
    assert code == 303
    _reset_settings_cache()
    data = load_settings()
    assert "model" not in data.get("harness", {})


def test_save_harness_model(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, _, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"token": TOKEN, "harness.model": "qwen38"}),
    )
    assert code == 303
    _reset_settings_cache()
    assert load_settings()["harness"]["model"] == "qwen38"


def test_minting_not_rendered_as_extra(isolate):
    isolate.write_text(json.dumps({
        "minting": {"extra": 1, "policy": "batch"},
        "custom_flag": 7,
    }))
    _reset_settings_cache()
    code, _, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    text = body.decode("utf-8")
    assert "u:minting" not in text
    assert "u:custom_flag" in text
    assert "name='minting.policy'" in text


def test_gyre_default_still_saves(isolate):
    isolate.write_text(json.dumps({"gyre_default": False}))
    _reset_settings_cache()
    code, _, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"gyre_default": "true", "token": TOKEN}),
    )
    assert code == 303
    _reset_settings_cache()
    assert load_settings()["gyre_default"] is True


def test_control_plane_harness_rendered_and_round_trips(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, _, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    text = body.decode("utf-8")
    assert "name='control_plane.harness'" in text
    assert "value='claude'" in text
    assert "value='grok'" in text
    assert "value='codex'" in text
    code, _, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"token": TOKEN, "control_plane.harness": "grok"}),
    )
    assert code == 303
    _reset_settings_cache()
    assert load_settings()["control_plane"]["harness"] == "grok"
    code, _, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    text = body.decode("utf-8")
    assert "name='control_plane.harness'" in text
    assert "value='grok' selected" in text


def test_control_plane_harness_codex_round_trips(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, _, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    assert "value='codex'" in body.decode("utf-8")
    code, _, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"token": TOKEN, "control_plane.harness": "codex"}),
    )
    assert code == 303
    _reset_settings_cache()
    assert load_settings()["control_plane"]["harness"] == "codex"
    code, _, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    assert "value='codex' selected" in body.decode("utf-8")


def test_control_plane_harness_rejects_unknown(isolate):
    isolate.write_text(json.dumps({"keep": 1}))
    _reset_settings_cache()
    before = isolate.read_text()
    code, hdrs, body = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"token": TOKEN, "control_plane.harness": "qwen"}),
    )
    assert code == 400
    assert "text/plain" in hdrs.get("content-type", "")
    assert b"control_plane.harness" in body
    assert isolate.read_text() == before


@pytest.fixture
def loopback_server():
    """Real HTTPServer on 127.0.0.1:0 — never 0.0.0.0, never the default port."""
    server = ui._bind_server(0, explicit=True, host="127.0.0.1")
    assert server is not None
    host, port = server.server_address
    assert host == "127.0.0.1"
    assert port != 0
    assert port != ui._DEFAULT_PORT
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield (host, port)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _loopback_exchange(addr, request: bytes, timeout=5.0, shutdown_write=True):
    host, port = addr
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.sendall(request)
        if shutdown_write:
            sock.shutdown(socket.SHUT_WR)
        chunks = []
        while True:
            try:
                buf = sock.recv(65536)
            except TimeoutError:
                break
            if not buf:
                break
            chunks.append(buf)
        return b"".join(chunks)
    finally:
        sock.close()


def test_loopback_persisted_token_accepted_and_rejected(loopback_server, tmp_path):
    path = tmp_path / "persisted-token"
    token = ui.resolve_ui_token(path)
    ui.SettingsHandler.auth_token = token
    code, hdrs, body = _split(
        _loopback_exchange(loopback_server, _http("GET", f"/?token={token}"))
    )
    assert code == 200
    assert "text/html" in hdrs.get("content-type", "")
    assert b"<form" in body.lower()
    code, _, body = _split(
        _loopback_exchange(loopback_server, _http("GET", "/?token=other-token-xxxxxxxxxxxxxxxxx"))
    )
    assert code == 403
    assert b"Forbidden" in body


def test_dispatch_accepts_persisted_token(tmp_path):
    path = tmp_path / "persisted-token"
    token = ui.resolve_ui_token(path)
    code, hdrs, body = _split(ui.dispatch(_http("GET", f"/?token={token}"), token))
    assert code == 200
    assert "text/html" in hdrs.get("content-type", "")
    assert b"<form" in body.lower()
    code, _, body = _split(
        ui.dispatch(_http("GET", "/?token=other-token-xxxxxxxxxxxxxxxxx"), token)
    )
    assert code == 403
    assert b"Forbidden" in body


def test_save_body_at_max_form_bytes_not_413(loopback_server):
    prefix = f"token={TOKEN}&p=".encode()
    body = prefix + b"x" * (ui._MAX_FORM_BYTES - len(prefix))
    assert len(body) == ui._MAX_FORM_BYTES
    code, _, _ = _split(
        _loopback_exchange(loopback_server, _http("POST", f"/save?token={TOKEN}", body=body))
    )
    assert code != 413


def test_save_body_over_max_form_bytes_413(loopback_server):
    # A 413 must be decided from Content-Length before reading the body.
    # Sending a full oversized request races the expected early TCP close.
    headers = {"Content-Length": str(ui._MAX_FORM_BYTES + 1)}
    code, hdrs, resp = _split(_loopback_exchange(
        loopback_server, _http("POST", f"/save?token={TOKEN}", body=b"", headers=headers)
    ))
    assert code == 413
    assert "text/plain" in hdrs.get("content-type", "")
    assert resp


def test_save_missing_content_length_411(loopback_server):
    raw = _loopback_exchange(
        loopback_server, _http("POST", f"/save?token={TOKEN}")
    )
    code, hdrs, body = _split(raw)
    assert code == 411
    assert "text/plain" in hdrs.get("content-type", "")
    assert body
    for bad in ("abc", "-1", "1.5", ""):
        raw = _loopback_exchange(
            loopback_server,
            _http("POST", f"/save?token={TOKEN}", headers={"Content-Length": bad}),
        )
        code, _, _ = _split(raw)
        assert code == 411, bad


def test_dispatch_form_size_gate():
    """Handler-level 411/413/max without binding a port."""
    code, _, _ = _split(ui.dispatch(_http("POST", f"/save?token={TOKEN}"), TOKEN))
    assert code == 411
    over = _http(
        "POST",
        f"/save?token={TOKEN}",
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Content-Length": str(ui._MAX_FORM_BYTES + 1),
        },
    )
    code, hdrs, body = _split(ui.dispatch(over, TOKEN))
    assert code == 413
    assert "text/plain" in hdrs.get("content-type", "")
    assert body
    prefix = f"token={TOKEN}&p=".encode()
    exact = prefix + b"x" * (ui._MAX_FORM_BYTES - len(prefix))
    code, _, _ = _split(
        ui.dispatch(_http("POST", f"/save?token={TOKEN}", body=exact), TOKEN)
    )
    assert code != 413


def test_save_still_serves_get_after_413(loopback_server):
    headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Content-Length": str(ui._MAX_FORM_BYTES + 1),
    }
    # No body, write side left open: rfile.read(MAX+1) would block, not 413.
    code, _, _ = _split(
        _loopback_exchange(
            loopback_server,
            _http("POST", f"/save?token={TOKEN}", headers=headers),
            timeout=2.0,
            shutdown_write=False,
        )
    )
    assert code == 413
    code, _, body = _split(
        _loopback_exchange(loopback_server, _http("GET", f"/?token={TOKEN}"))
    )
    assert code == 200
    assert b"<form" in body.lower()


def _model_values(entries):
    names = []
    for item in entries:
        if isinstance(item, dict):
            names.append(str(item.get("value", "")))
        else:
            names.append(str(item))
    return names


def _write_custom_grok_home(tmp_path, monkeypatch):
    home = tmp_path / "grok-home-choices"
    home.mkdir()
    (home / "config.toml").write_text(
        "[model.alpha_choice]\n"
        'base_url = "https://secret.example/v1"\n'
        'api_key = "sk-secret-must-not-leak"\n'
        "\n"
        "[model.beta_choice]\n"
        'base_url = "https://other.example/v1"\n'
        'api_key = "super-secret-key-value"\n',
        encoding="utf-8",
    )
    _write_grok_cache(home)
    monkeypatch.setenv("GROK_HOME", str(home))
    return home


def test_choices_requires_token_loopback(loopback_server):
    code, _, body = _split(_loopback_exchange(loopback_server, _http("GET", "/choices")))
    assert code in (401, 403)
    assert b"Forbidden" in body or b"Unauthorized" in body


def test_choices_wrong_token_loopback(loopback_server):
    code, _, body = _split(
        _loopback_exchange(loopback_server, _http("GET", "/choices?token=nope"))
    )
    assert code in (401, 403)
    assert b"Forbidden" in body or b"Unauthorized" in body


def test_choices_payload_custom_models_loopback(loopback_server, tmp_path, monkeypatch):
    _write_custom_grok_home(tmp_path, monkeypatch)
    code, hdrs, body = _split(
        _loopback_exchange(loopback_server, _http("GET", f"/choices?token={TOKEN}"))
    )
    assert code == 200
    assert "json" in hdrs.get("content-type", "")
    data = json.loads(body)
    assert set(data) == {"control_plane.harness", "harness.worker", "harness.model"}
    assert "grok" in data["harness.worker"]
    assert "claude" in data["control_plane.harness"]
    assert "grok" in data["control_plane.harness"]
    assert "codex" in data["control_plane.harness"]
    grok_models = _model_values(data["harness.model"]["grok"])
    assert "grok-4.7" in grok_models
    assert "grok-4.5" in grok_models
    assert "grok-4.6" in grok_models
    assert "grok-4" not in grok_models  # retired: the vendor no longer lists it
    assert "alpha_choice" in grok_models
    assert "beta_choice" in grok_models
    assert b"https://secret.example" not in body
    assert b"https://other.example" not in body
    assert b"sk-secret-must-not-leak" not in body
    assert b"super-secret-key-value" not in body
    assert b"base_url" not in body
    assert b"api_key" not in body


def test_choices_via_dispatch(isolate, tmp_path, monkeypatch):
    _write_custom_grok_home(tmp_path, monkeypatch)
    code, _, body = _call("GET", "/choices")
    assert code in (401, 403)
    code, hdrs, body = _call("GET", f"/choices?token={TOKEN}")
    assert code == 200
    assert "json" in hdrs.get("content-type", "")
    data = json.loads(body)
    assert "control_plane.harness" in data
    assert data["control_plane.harness"] == ["claude", "grok", "codex"]
    assert "harness.worker" in data
    assert "harness.model" in data
    assert "grok" in data["harness.worker"]
    grok_models = _model_values(data["harness.model"]["grok"])
    assert "grok-4.7" in grok_models
    assert "grok-4.5" in grok_models
    assert "grok-4.6" in grok_models
    assert "grok-4" not in grok_models  # retired: the vendor no longer lists it
    assert "alpha_choice" in grok_models
    assert "beta_choice" in grok_models
    assert b"sk-secret-must-not-leak" not in body
    assert b"super-secret-key-value" not in body
    assert b"https://secret.example" not in body
    assert b"base_url" not in body
    assert b"api_key" not in body


def test_form_selects_and_current_values(isolate):
    isolate.write_text(json.dumps({
        "control_plane": {"harness": "grok"},
        "harness": {"worker": "grok", "model": "grok-4.6"},
    }))
    _reset_settings_cache()
    code, _, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    text = body.decode("utf-8")
    assert "name='control_plane.harness'" in text
    assert "name='harness.worker'" in text
    assert "name='harness.model'" in text
    assert "<select id='f-control_plane.harness'" in text
    assert "<select id='f-harness.worker'" in text
    assert "<select id='f-harness.model'" in text
    assert "value='grok' selected" in text
    assert "value='grok-4.6' selected" in text
    assert "choices?token=" in text


_FALLBACK_WARNING = "Worker list is a fallback, not the registry"


def _fresh_harness(monkeypatch, finder=None):
    """Forget the cached tessera harness so the next render re-resolves it."""
    monkeypatch.setattr(ui, "_harness_mod", None)
    monkeypatch.setattr(ui, "_harness_error", None)
    monkeypatch.setattr(ui, "_logged_registry_problem", None)
    monkeypatch.delitem(sys.modules, "tessera_harness", raising=False)
    if finder is not None:
        monkeypatch.setattr(ui, "_find_harness_py", finder)


def _worker_page():
    code, _, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    return body.decode("utf-8")


def test_worker_list_has_no_warning_when_harness_loads(isolate, monkeypatch):
    _fresh_harness(monkeypatch)
    names, problem = ui._registry()
    assert problem is None
    assert {"claude", "codex", "grok"} <= set(names)
    assert _FALLBACK_WARNING not in _worker_page()


def test_worker_fallback_is_visible_when_harness_missing(isolate, monkeypatch, capsys):
    _fresh_harness(monkeypatch, finder=lambda: None)
    text = _worker_page()
    assert _FALLBACK_WARNING in text
    assert "tessera/harness.py not found" in text
    assert "<select id='f-harness.worker'" in text
    assert ui._worker_choices() == ["grok"]
    _worker_page()
    err = capsys.readouterr().err
    assert err.count("worker list is a fallback") == 1


def test_worker_fallback_reports_load_failure_without_the_message(isolate, tmp_path, monkeypatch):
    bad = tmp_path / "harness.py"
    bad.write_text('raise RuntimeError("secret-detail-xyz")\n', encoding="utf-8")
    _fresh_harness(monkeypatch, finder=lambda: bad)
    text = _worker_page()
    assert _FALLBACK_WARNING in text
    assert "failed to load (RuntimeError)" in text
    assert "secret-detail-xyz" not in text


def test_worker_fallback_reports_empty_registry(isolate, tmp_path, monkeypatch):
    empty = tmp_path / "harness.py"
    empty.write_text("_ADAPTERS = {}\n", encoding="utf-8")
    _fresh_harness(monkeypatch, finder=lambda: empty)
    assert _FALLBACK_WARNING in _worker_page()
    assert ui._registry() == (["grok"], "tessera/harness.py registers no worker adapters")


def test_unknown_model_disabled_option():
    html = ui.render_form_fields({"harness": {"model": "not-in-choices-xyz"}})
    assert "selected disabled" in html
    assert "not-in-choices-xyz" in html
    assert "name='harness.model'" in html


def test_form_custom_model_labels_omit_secrets(isolate, tmp_path, monkeypatch):
    _write_custom_grok_home(tmp_path, monkeypatch)
    isolate.write_text("{}")
    _reset_settings_cache()
    html = ui.render_form_fields(load_settings())
    assert "alpha_choice (custom, via grok CLI)" in html
    assert "beta_choice (custom, via grok CLI)" in html
    assert "https://secret.example" not in html
    assert "sk-secret-must-not-leak" not in html
    assert "super-secret-key-value" not in html


def _choices():
    code, _, body = _call("GET", f"/choices?token={TOKEN}")
    assert code == 200
    return json.loads(body)["harness.model"]


def test_models_come_from_each_vendors_own_catalog():
    models = _choices()
    # Families by newest version, versions newest first, nothing written in gaius.
    assert _model_values(models["claude"]) == [
        "claude-opus-5-5", "claude-opus-4-8", "claude-fable-5-1",
        "claude-mythos-5-1", "claude-3-5-haiku",
    ]
    assert _model_values(models["codex"]) == ["gpt-6.1-sol", "gpt-5.6-sol"]  # gpt-5.5 is hidden
    assert _model_values(models["grok"]) == [
        "grok-4.7", "grok-4.6", "grok-4.5", "grok-4.7-build-fast",
    ]
    top = models["claude"][0]
    assert top == {
        "value": "claude-opus-5-5",
        "label": "Opus 5.5 (claude-opus-5-5, latest)",
        "group": "Opus",
    }
    assert models["claude"][1]["label"] == "Opus 4.8 (claude-opus-4-8)"


def test_new_vendor_release_appears_without_a_code_change(tmp_path):
    cache = tmp_path / "home" / ".grok" / "models_cache.json"
    assert "grok-4.8" not in _model_values(_choices()["grok"])
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["models"]["grok-4.8"] = _grok_entry("grok-4.8", "Grok 4.8")
    cache.write_text(json.dumps(data), encoding="utf-8")
    grok = _choices()["grok"]
    assert _model_values(grok)[0] == "grok-4.8"
    assert grok[0]["label"] == "Grok 4.8 (grok-4.8, latest)"
    assert "(grok-4.7, latest)" not in "".join(m["label"] for m in grok)


def test_page_groups_models_by_family(isolate):
    isolate.write_text(json.dumps({"harness": {"worker": "claude", "model": "claude-opus-5-5"}}))
    _reset_settings_cache()
    code, _, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    text = body.decode("utf-8")
    assert "<optgroup label='Opus'>" in text
    assert "<optgroup label='Mythos'>" in text
    assert (
        "<option value='claude-opus-5-5' selected>Opus 5.5 (claude-opus-5-5, latest)</option>"
        in text
    )
    assert text.count("<optgroup") == text.count("</optgroup>")


def test_unreadable_catalog_is_stated_and_logged_once(isolate, tmp_path, capsys):
    (tmp_path / "home" / ".grok" / "models_cache.json").unlink()
    isolate.write_text(json.dumps({"harness": {"worker": "grok"}}))
    _reset_settings_cache()
    page = ui.render_form_fields(load_settings())
    assert "class='help models-note warn' data-worker='grok'>Model list for grok" in page
    assert "does not exist yet" in page
    assert "<input id='f-harness.model' type='text'" in page      # type a model id instead
    assert "<select id='f-harness.model'" not in page
    ui.render_form_fields(load_settings())
    assert capsys.readouterr().err.count("model list unavailable: grok:") == 1


def test_only_the_selected_workers_note_is_visible(isolate):
    isolate.write_text(json.dumps({"harness": {"worker": "codex"}}))
    _reset_settings_cache()
    page = ui.render_form_fields(load_settings())
    assert "data-worker='codex'>Models from the codex model cache" in page
    assert "data-worker='grok' hidden>" in page
    assert "data-worker='claude' hidden>" in page
    assert "models-note warn" not in page


def test_a_worker_with_a_fixed_list_shows_exactly_that_list(isolate):
    # 2026-12-30: tessera got the opencode worker, and the page said that its model list could not be read.
    only = ui._load_harness_mod()._ADAPTERS["opencode"].only_models
    assert only
    assert [m["value"] for m in ui._models_for_worker("opencode")] == list(only)
    isolate.write_text(json.dumps({"harness": {"worker": "opencode"}}))
    _reset_settings_cache()
    assert "data-worker='opencode'>Models from the table in tessera" in ui.render_form_fields(load_settings())


def test_healthy_catalogs_leave_no_warning_on_the_page(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    assert "models-note warn" not in ui.render_form_fields(load_settings())


def test_save_model_not_in_choices_still_saves(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, _, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"token": TOKEN, "harness.model": "customsave99"}),
    )
    assert code == 303
    _reset_settings_cache()
    assert load_settings()["harness"]["model"] == "customsave99"


_ABS_URL = re.compile(
    r"""(?:href|action|src)\s*=\s*['"]/|(?:fetch|register)\(\s*['"]/"""
)


def test_rendered_page_relative_urls_and_pwa_links(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, _, body = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    text = body.decode("utf-8")
    assert "action='save?token=" in text
    assert "manifest.webmanifest" in text
    assert "sw.js" in text
    assert _ABS_URL.search(text) is None
    assert "Location:" not in text
    assert "fetch('choices?token=" in text
    assert "navigator.serviceWorker.register('sw.js')" in text
    assert "<link rel='manifest' href='manifest.webmanifest'>" in text
    assert "<link rel='icon' href='icon.svg' type='image/svg+xml'>" in text
    assert "<link rel='apple-touch-icon' href='apple-touch-icon.png'>" in text
    assert "<meta name='theme-color' content='#0b0f14'>" in text
    assert "<meta name='apple-mobile-web-app-capable' content='yes'>" in text
    assert "<meta name='apple-mobile-web-app-title' content='gaius'>" in text


def test_query_token_sets_cookie_without_secure(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, hdrs, _ = _call("GET", f"/?token={TOKEN}")
    assert code == 200
    cookie = hdrs.get("set-cookie", "")
    assert f"gaius_ui_token={TOKEN}" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=Strict" in cookie
    assert "Max-Age=31536000" in cookie
    assert "Secure" not in cookie
    assert "Path=/" in cookie


def test_https_forwarded_proto_sets_secure_cookie(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, hdrs, _ = _call(
        "GET",
        f"/?token={TOKEN}",
        headers={"X-Forwarded-Proto": "https"},
    )
    assert code == 200
    cookie = hdrs.get("set-cookie", "")
    assert "Secure" in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=Strict" in cookie
    assert f"gaius_ui_token={TOKEN}" in cookie


def test_forwarded_prefix_sets_cookie_path(isolate):
    isolate.write_text("{}")
    _reset_settings_cache()
    code, hdrs, _ = _call(
        "GET",
        f"/?token={TOKEN}",
        headers={"X-Forwarded-Prefix": "/ui"},
    )
    assert code == 200
    cookie = hdrs.get("set-cookie", "")
    assert "Path=/ui" in cookie
    assert re.search(r"(?:^|; )Path=/ui(?:;|$)", cookie)
    assert "HttpOnly" in cookie
    assert "SameSite=Strict" in cookie
    assert "Secure" not in cookie


def test_cookie_only_get_accepted(isolate):
    isolate.write_text(json.dumps({"gyre_default": True}))
    _reset_settings_cache()
    code, hdrs, body = _call(
        "GET",
        "/",
        headers={"Cookie": f"gaius_ui_token={TOKEN}"},
    )
    assert code == 200
    assert "text/html" in hdrs.get("content-type", "")
    assert b"<form" in body.lower()
    assert "gaius_ui_token=" not in hdrs.get("set-cookie", "")


def test_wrong_cookie_without_token_forbidden(isolate):
    code, _, body = _call(
        "GET",
        "/",
        headers={"Cookie": "gaius_ui_token=wrong-token-value-aaabbbcccdddeee"},
    )
    assert code == 403
    assert b"Forbidden" in body


def test_save_authenticated_by_cookie_omits_token(isolate):
    isolate.write_text(json.dumps({"gyre_default": False}))
    _reset_settings_cache()
    code, hdrs, _ = _call(
        "POST",
        "/save",
        body=urlencode({"gyre_default": "true"}),
        headers={"Cookie": f"gaius_ui_token={TOKEN}"},
    )
    assert code == 303
    assert hdrs.get("location") == "./?saved=1"
    assert "token=" not in hdrs.get("location", "")
    _reset_settings_cache()
    assert load_settings()["gyre_default"] is True


def test_save_authenticated_by_query_keeps_token(isolate):
    isolate.write_text(json.dumps({"gyre_default": False}))
    _reset_settings_cache()
    code, hdrs, _ = _call(
        "POST",
        f"/save?token={TOKEN}",
        body=urlencode({"gyre_default": "true", "token": TOKEN}),
    )
    assert code == 303
    assert hdrs.get("location") == f"./?saved=1&token={TOKEN}"
    _reset_settings_cache()
    assert load_settings()["gyre_default"] is True


def test_manifest_public_and_relative(isolate):
    code, hdrs, body = _call("GET", "/manifest.webmanifest")
    assert code == 200
    assert hdrs.get("content-type", "").split(";")[0].strip() == "application/manifest+json"
    data = json.loads(body)
    assert data["start_url"] == "./"
    assert data["scope"] == "./"
    assert data["name"] == "gaius settings"
    assert data["short_name"] == "gaius"
    assert data["display"] == "standalone"


def test_sw_js_public(isolate):
    code, hdrs, body = _call("GET", "/sw.js")
    assert code == 200
    assert "javascript" in hdrs.get("content-type", "")
    assert hdrs.get("content-type", "").split(";")[0].strip() == "application/javascript"
    assert hdrs.get("cache-control") == "no-store"
    text = body.decode("utf-8")
    assert "icon.svg" in text
    assert "apple-touch-icon.png" in text
    assert "manifest.webmanifest" in text


def test_icon_svg_public(isolate):
    code, hdrs, body = _call("GET", "/icon.svg")
    assert code == 200
    assert "image/svg+xml" in hdrs.get("content-type", "")
    assert b"<svg" in body
    assert b"href=" not in body
    assert b"xlink" not in body


def test_apple_touch_icon_png_public(isolate):
    code, hdrs, body = _call("GET", "/apple-touch-icon.png")
    assert code == 200
    assert "image/png" in hdrs.get("content-type", "")
    assert body.startswith(b"\x89PNG")
    assert body[12:16] == b"IHDR"
    width, height = struct.unpack(">II", body[16:24])
    assert width == 180
    assert height == 180


def test_choices_still_forbidden_without_token_or_cookie(isolate):
    code, _, body = _call("GET", "/choices")
    assert code == 403
    assert b"Forbidden" in body


# --- proxy SSO -------------------------------------------------------------
# The identity header alone is forgeable by anything that can reach the bound
# port, so every one of these asserts the pairing: secret AND allow-listed
# identity. The forgery cases are the point of the feature, not edge cases.

PROXY_SECRET = "proxy-secret-value-fffggghhhiiijjj"
SSO_EMAIL = "operator@example.test"


@pytest.fixture
def arm_sso():
    ui.SettingsHandler.proxy_secret = PROXY_SECRET
    ui.SettingsHandler.sso_allow = frozenset({SSO_EMAIL})
    yield
    ui.SettingsHandler.proxy_secret = ""
    ui.SettingsHandler.sso_allow = frozenset()


def _sso_headers(secret=PROXY_SECRET, email=SSO_EMAIL):
    headers = {}
    if secret is not None:
        headers["X-Gaius-Proxy-Auth"] = secret
    if email is not None:
        headers["X-Auth-Request-Email"] = email
    return headers


def test_sso_accepted_without_token(isolate, arm_sso):
    isolate.write_text(json.dumps({"gyre_default": True}))
    _reset_settings_cache()
    code, _, body = _call("GET", "/", headers=_sso_headers())
    assert code == 200
    assert "gyre_default" in body.decode("utf-8")


def test_sso_forged_identity_without_secret_forbidden(isolate, arm_sso):
    code, _, body = _call("GET", "/", headers=_sso_headers(secret=None))
    assert code == 403
    assert b"Forbidden" in body


def test_sso_wrong_secret_forbidden(isolate, arm_sso):
    code, _, _ = _call("GET", "/", headers=_sso_headers(secret="not-the-secret"))
    assert code == 403


def test_sso_identity_not_on_allow_list_forbidden(isolate, arm_sso):
    code, _, _ = _call("GET", "/", headers=_sso_headers(email="intruder@example.test"))
    assert code == 403


def test_sso_secret_without_identity_forbidden(isolate, arm_sso):
    code, _, _ = _call("GET", "/", headers=_sso_headers(email=None))
    assert code == 403


def test_sso_off_when_allow_list_empty(isolate):
    ui.SettingsHandler.proxy_secret = PROXY_SECRET
    ui.SettingsHandler.sso_allow = frozenset()
    code, _, _ = _call("GET", "/", headers=_sso_headers())
    assert code == 403


def test_sso_off_when_no_secret_configured(isolate):
    ui.SettingsHandler.proxy_secret = ""
    ui.SettingsHandler.sso_allow = frozenset({SSO_EMAIL})
    code, _, _ = _call("GET", "/", headers=_sso_headers())
    assert code == 403


def test_sso_identity_match_is_case_insensitive(isolate, arm_sso):
    code, _, _ = _call("GET", "/", headers=_sso_headers(email="OPERATOR@Example.Test"))
    assert code == 200


def test_sso_page_never_embeds_the_bearer_token(isolate, arm_sso):
    """An SSO browser must not receive a credential that outlives the sign-in."""
    code, hdrs, body = _call("GET", "/", headers=_sso_headers())
    assert code == 200
    text = body.decode("utf-8")
    assert TOKEN not in text
    assert PROXY_SECRET not in text
    assert "set-cookie" not in hdrs


def test_sso_save_round_trips_and_hides_token_in_redirect(isolate, arm_sso):
    isolate.write_text(json.dumps({"gyre_default": False}))
    _reset_settings_cache()
    body = urlencode({"gyre_default": "on", "token": ""})
    code, hdrs, _ = _call("POST", "/save", body=body, headers=_sso_headers())
    assert code in (302, 303)
    location = hdrs.get("location", "")
    assert "token=" not in location
    assert TOKEN not in location
    _reset_settings_cache()
    assert load_settings()["gyre_default"] is True


def test_sso_forged_identity_cannot_write(isolate, arm_sso):
    isolate.write_text(json.dumps({"gyre_default": False}))
    _reset_settings_cache()
    body = urlencode({"gyre_default": "on", "token": ""})
    code, _, _ = _call("POST", "/save", body=body, headers=_sso_headers(secret=None))
    assert code == 403
    _reset_settings_cache()
    assert load_settings()["gyre_default"] is False


def test_read_sso_allow_missing_file_is_empty(tmp_path):
    assert ui.read_sso_allow(tmp_path / "absent") == frozenset()


def test_read_sso_allow_parses_comments_blanks_and_case(tmp_path):
    path = tmp_path / "allow"
    path.write_text("# comment\n\nOne@Example.Test\ntwo@example.test  # trailing\n")
    assert ui.read_sso_allow(path) == frozenset(
        {"one@example.test", "two@example.test"}
    )


def test_read_sso_allow_rejects_symlink(tmp_path):
    target = tmp_path / "real"
    target.write_text("a@example.test\n")
    link = tmp_path / "link"
    link.symlink_to(target)
    with pytest.raises(ui.UiTokenError):
        ui.read_sso_allow(link)


def test_resolve_proxy_secret_creates_0600_file(tmp_path):
    path = tmp_path / "ui-proxy-secret"
    secret = ui.resolve_proxy_secret(path)
    assert len(secret) >= 32
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert ui.resolve_proxy_secret(path) == secret


def test_resolve_proxy_secret_rejects_group_other_mode(tmp_path):
    path = tmp_path / "ui-proxy-secret"
    path.write_text(PROXY_SECRET + "\n")
    os.chmod(path, 0o644)
    with pytest.raises(ui.UiTokenError):
        ui.resolve_proxy_secret(path)
