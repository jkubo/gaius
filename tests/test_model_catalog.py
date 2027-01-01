"""Worker model discovery reads the vendor's own catalog; no model id lives in gaius."""
import json
import os
import subprocess
import time

import pytest

from gaius import model_catalog as mc

_REAL_SPAWN = mc._spawn
_SECRET = "sk-secret-must-not-leak"


@pytest.fixture(autouse=True)
def vendor_home(tmp_path, monkeypatch):
    """A throwaway HOME and an empty PATH, with every CLI spawn recorded instead of run."""
    home = tmp_path / "home"
    home.mkdir()
    bindir = tmp_path / "bin"
    bindir.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(bindir))
    monkeypatch.delenv("GROK_HOME", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    spawned = []
    monkeypatch.setattr(mc, "_spawn", spawned.append)
    mc._MEMO.clear()
    mc._ATTEMPTED.clear()
    mc._SHIMS.clear()
    yield spawned
    mc._MEMO.clear()
    mc._ATTEMPTED.clear()
    mc._SHIMS.clear()


def _grok(tmp_path, slugs, **info):
    cache = tmp_path / "home" / ".grok" / "models_cache.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    models = {
        slug: {"info": {"id": slug, "name": slug.upper(), "hidden": False, **info},
               "api_key": _SECRET}
        for slug in slugs
    }
    cache.write_text(json.dumps({"models": models}), encoding="utf-8")
    return cache


def _codex(tmp_path, rows):
    cache = tmp_path / "home" / ".codex" / "models_cache.json"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"models": rows}), encoding="utf-8")
    return cache


def _cli(tmp_path, name):
    path = tmp_path / "bin" / name
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _claude_binary(tmp_path, payload: bytes):
    path = tmp_path / "bin" / "claude"
    path.write_bytes(payload)
    path.chmod(0o755)
    return str(path)


def _values(catalog):
    return [m.value for m in catalog.models]


# --- ordering -------------------------------------------------------------


def test_versions_sort_numerically_not_as_text(tmp_path):
    _grok(tmp_path, ["grok-4.9", "grok-4.10", "grok-4.7"])
    assert _values(mc.discover("grok")) == ["grok-4.10", "grok-4.9", "grok-4.7"]


def test_families_follow_their_newest_version(tmp_path):
    _codex(tmp_path, [
        {"slug": "gpt-5.6-terra", "visibility": "list"},
        {"slug": "gpt-6.1-sol", "visibility": "list"},
        {"slug": "gpt-6-luna", "visibility": "list"},
        {"slug": "gpt-5.6-luna", "visibility": "list"},
    ])
    catalog = mc.discover("codex")
    assert [(m.family, m.version) for m in catalog.models] == [
        ("sol", (6, 1)), ("luna", (6,)), ("luna", (5, 6)), ("terra", (5, 6)),
    ]


def test_a_tie_goes_to_the_family_with_more_releases(tmp_path):
    _grok(tmp_path, ["grok-4.7-build-fast", "grok-4.7", "grok-4.6"])
    assert _values(mc.discover("grok")) == ["grok-4.7", "grok-4.6", "grok-4.7-build-fast"]


def test_latest_marks_the_newest_version_of_each_family(tmp_path):
    _codex(tmp_path, [
        {"slug": "gpt-6.1-sol", "visibility": "list"},
        {"slug": "gpt-5.6-sol", "visibility": "list"},
        {"slug": "gpt-6-luna", "visibility": "list"},
    ])
    assert {m.value: m.latest for m in mc.discover("codex").models} == {
        "gpt-6.1-sol": True, "gpt-5.6-sol": False, "gpt-6-luna": True,
    }


def test_an_id_without_a_version_is_never_latest(tmp_path):
    _codex(tmp_path, [{"slug": "codex-auto", "visibility": "list"}])
    (model,) = mc.discover("codex").models
    assert model.version == () and model.latest is False


# --- filtering and secrets -------------------------------------------------


def test_what_the_vendor_hides_is_not_offered(tmp_path):
    _codex(tmp_path, [
        {"slug": "gpt-6.1-sol", "visibility": "list"},
        {"slug": "gpt-5.5", "visibility": "hide"},
    ])
    _grok(tmp_path, ["grok-4.7"])
    cache = tmp_path / "home" / ".grok" / "models_cache.json"
    data = json.loads(cache.read_text(encoding="utf-8"))
    data["models"]["grok-old"] = {"info": {"id": "grok-old", "hidden": True}}
    cache.write_text(json.dumps(data), encoding="utf-8")
    assert _values(mc.discover("codex")) == ["gpt-6.1-sol"]
    assert _values(mc.discover("grok")) == ["grok-4.7"]


def test_ids_a_worker_would_refuse_are_dropped(tmp_path):
    _codex(tmp_path, [
        {"slug": "gpt-6.1-sol", "visibility": "list"},
        {"slug": "--dangerous", "visibility": "list"},
        {"slug": "has space", "visibility": "list"},
        {"slug": "x" * 200, "visibility": "list"},
        {"slug": 7, "visibility": "list"},
    ])
    assert _values(mc.discover("codex")) == ["gpt-6.1-sol"]


def test_credentials_beside_a_model_are_never_read(tmp_path):
    _grok(tmp_path, ["grok-4.7"], base_url="https://secret.example/v1")
    catalog = mc.discover("grok")
    assert _SECRET not in repr(catalog)
    assert "secret.example" not in repr(catalog)


# --- caching ---------------------------------------------------------------


def test_an_unchanged_file_is_not_parsed_again(tmp_path, monkeypatch):
    _grok(tmp_path, ["grok-4.7"])
    first = mc.discover("grok")
    monkeypatch.setattr(mc.json, "loads", lambda *_: pytest.fail("re-parsed an unchanged file"))
    assert mc.discover("grok") is first


def test_a_changed_file_is_read_again(tmp_path):
    cache = _grok(tmp_path, ["grok-4.7"])
    assert _values(mc.discover("grok")) == ["grok-4.7"]
    _grok(tmp_path, ["grok-4.8", "grok-4.7"])
    assert cache.exists()
    assert _values(mc.discover("grok")) == ["grok-4.8", "grok-4.7"]


# --- refreshing a stale cache ------------------------------------------------


def _age(path, seconds):
    old = time.time() - seconds
    os.utime(path, (old, old))


def test_a_fresh_cache_does_not_start_the_cli(tmp_path, vendor_home):
    _cli(tmp_path, "grok")
    _grok(tmp_path, ["grok-4.7"])
    mc.discover("grok")
    assert vendor_home == []


def test_a_stale_cache_asks_the_cli_once_then_waits(tmp_path, vendor_home):
    grok = _cli(tmp_path, "grok")
    _age(_grok(tmp_path, ["grok-4.7"]), mc.REFRESH_AFTER_S + 60)
    mc.discover("grok")
    mc.discover("grok")
    assert vendor_home == [[str(grok), "models"]]


def test_codex_is_asked_for_its_catalog(tmp_path, vendor_home):
    codex = _cli(tmp_path, "codex")
    _age(_codex(tmp_path, [{"slug": "gpt-6.1-sol", "visibility": "list"}]), mc.REFRESH_AFTER_S + 60)
    mc.discover("codex")
    assert vendor_home == [[str(codex), "debug", "models"]]


def test_a_missing_cache_asks_the_cli_and_says_what_is_missing(tmp_path, vendor_home):
    _cli(tmp_path, "grok")
    catalog = mc.discover("grok")
    assert len(vendor_home) == 1
    assert catalog.models == ()
    assert "models_cache.json does not exist yet" in catalog.problem


def test_no_cli_on_path_means_no_refresh_attempt(tmp_path, vendor_home):
    _age(_grok(tmp_path, ["grok-4.7"]), mc.REFRESH_AFTER_S + 60)
    assert _values(mc.discover("grok")) == ["grok-4.7"]
    assert vendor_home == []


def test_a_failed_refresh_still_reads_what_is_on_disk(tmp_path, monkeypatch):
    _cli(tmp_path, "grok")
    _age(_grok(tmp_path, ["grok-4.7"]), mc.REFRESH_AFTER_S + 60)

    def broken(argv):
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(mc, "_spawn", broken)
    assert _values(mc.discover("grok")) == ["grok-4.7"]


def test_the_cli_runs_without_the_callers_environment(tmp_path, monkeypatch):
    seen = {}

    def fake_run(argv, **kwargs):
        seen.update(kwargs)

    monkeypatch.setattr(mc.subprocess, "run", fake_run)
    monkeypatch.setenv("GAIUS_UI_PROXY_SECRET", _SECRET)
    _REAL_SPAWN(["grok", "models"])
    assert "GAIUS_UI_PROXY_SECRET" not in seen["env"]
    assert seen["env"]["HOME"] == str(tmp_path / "home")
    assert seen["timeout"] == mc.REFRESH_TIMEOUT_S
    assert seen["stdin"] == subprocess.DEVNULL


# --- unreadable caches -------------------------------------------------------


@pytest.mark.parametrize("payload,reason", [
    ("{not json", "is unreadable (JSONDecodeError)"),
    ('{"models": 3}', "is unreadable (ValueError)"),
    ('{"models": {}}', "lists no models"),
])
def test_a_bad_cache_says_why(tmp_path, payload, reason):
    cache = tmp_path / "home" / ".grok" / "models_cache.json"
    cache.parent.mkdir(parents=True)
    cache.write_text(payload, encoding="utf-8")
    catalog = mc.discover("grok")
    assert catalog.models == ()
    assert reason in catalog.problem
    assert catalog.problem.startswith("~/.grok/models_cache.json")


def test_grok_home_and_codex_home_are_honoured(tmp_path, monkeypatch):
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "models_cache.json").write_text(
        json.dumps({"models": [{"slug": "gpt-9-sol", "visibility": "list"}]}), encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(other))
    assert _values(mc.discover("codex")) == ["gpt-9-sol"]


def test_a_worker_with_no_discovery_says_so():
    catalog = mc.discover("nope")
    assert catalog.models == ()
    assert "no model discovery is wired for the nope worker" == catalog.problem


# --- the claude executable's model table --------------------------------------

_TABLE = (
    b'junk\x00{id:"claude-opus-5-5",family:"opus",display_name:"Opus 5.5",x:1},'
    b'{id:"claude-sonnet-5-5",family:"sonnet",display_name:"Sonnet 5.5"},'
    b'{id:"claude-mythos-5-1",family:"mythos",display_name:"Mythos 5.1"},'
    b'{id:"claude-3-5-haiku",family:"haiku",display_name:"Haiku 3.5"}\x00junk'
)


def test_the_claude_table_is_read_from_the_executable(tmp_path):
    catalog = mc.discover("claude", claude_binary=_claude_binary(tmp_path, _TABLE))
    assert catalog.problem is None
    assert [(m.value, m.family, m.version) for m in catalog.models] == [
        ("claude-opus-5-5", "opus", (5, 5)),
        ("claude-sonnet-5-5", "sonnet", (5, 5)),
        ("claude-mythos-5-1", "mythos", (5, 1)),
        ("claude-3-5-haiku", "haiku", (3, 5)),     # legacy id order: the version comes from the name
    ]
    assert catalog.source == "claude CLI built-in model table"


def test_packed_claude_labels_require_matching_ids_and_sort_numerically(tmp_path):
    pool = (b"BunStandalone\x00Claude Sonnet 5.6scriptClaude Sonnet 5.10other"
            b"claude-sonnet-5-10text.us.anthropic.claude-sonnet-5-6other"
            b"Claude Sonnet 5.6Claude Opus 5.6claude-haiku-5-6")
    catalog = mc.discover("claude", claude_binary=_claude_binary(tmp_path, pool))
    assert catalog.problem is None
    assert catalog.source == "claude CLI packed model names and IDs"
    assert catalog.models == (
        mc.Model("claude-sonnet-5-10", "Claude Sonnet 5.10", "sonnet", (5, 10), True),
        mc.Model("claude-sonnet-5-6", "Claude Sonnet 5.6", "sonnet", (5, 6)),
    )


@pytest.mark.parametrize("payload", [
    b"Claude Sonnet 5.6 claude-sonnet-5-6",
    b"BunStandalone Claude Sonnet 5.6 claude-sonnet-5-60 claude-sonnet-5-6-20261201",
    b"BunStandalone Claude Sonnet 5.60 claude-sonnet-5-6",
    b"BunStandalone Claude Sonnet 5.6" + b" " * 9000 + b"claude-sonnet-5-6",
])
def test_unrelated_or_partial_claude_strings_are_not_choices(tmp_path, payload):
    catalog = mc.discover("claude", claude_binary=_claude_binary(tmp_path, payload))
    assert not catalog.models
    assert "no model table found" in catalog.problem


def test_structured_claude_entries_take_priority_over_packed_strings(tmp_path):
    binary = _claude_binary(tmp_path, _TABLE + b"BunStandalone Claude Opus 9.9claude-opus-9-9")
    catalog = mc.discover("claude", claude_binary=binary)
    assert len(catalog.models) == 4
    assert "claude-opus-9-9" not in _values(catalog)


def test_a_table_repeated_in_the_binary_is_listed_once(tmp_path):
    catalog = mc.discover("claude", claude_binary=_claude_binary(tmp_path, _TABLE * 3))
    assert len(catalog.models) == 4


def test_quoted_keys_are_accepted_too(tmp_path):
    payload = b'{"id":"claude-opus-6","family":"opus","display_name":"Opus 6"}'
    catalog = mc.discover("claude", claude_binary=_claude_binary(tmp_path, payload))
    assert _values(catalog) == ["claude-opus-6"]


def test_a_new_release_in_a_newer_executable_is_picked_up(tmp_path):
    binary = _claude_binary(tmp_path, _TABLE)
    assert "claude-opus-6" not in _values(mc.discover("claude", claude_binary=binary))
    newer = _TABLE + b'{id:"claude-opus-6",family:"opus",display_name:"Opus 6"}'
    _claude_binary(tmp_path, newer)
    assert _values(mc.discover("claude", claude_binary=binary))[0] == "claude-opus-6"


def test_the_scan_is_cached_per_executable(tmp_path):
    binary = _claude_binary(tmp_path, _TABLE)
    assert mc.discover("claude", claude_binary=binary) is mc.discover("claude", claude_binary=binary)


def test_an_executable_without_a_table_says_so(tmp_path):
    catalog = mc.discover("claude", claude_binary=_claude_binary(tmp_path, b"#!/bin/sh\nexec claude\n"))
    assert catalog.models == ()
    assert "no model table found in the claude executable" in catalog.problem


def test_an_empty_executable_is_a_problem_not_a_crash(tmp_path):
    catalog = mc.discover("claude", claude_binary=_claude_binary(tmp_path, b""))
    assert catalog.models == ()
    assert "could not read claude" in catalog.problem


def test_a_missing_claude_executable_is_reported(tmp_path):
    catalog = mc.discover("claude", claude_binary=None)
    assert catalog.models == ()
    assert catalog.problem == "the claude executable was not found on PATH"


# --- a mise shim in front of claude ---------------------------------------
#
# Under a systemd user unit PATH reaches the mise shim (a symlink to mise
# itself) before any wrapper script, so the executable to scan is whatever
# `mise which claude` names, not the file the symlink resolves to.


def _shim(tmp_path, real: str):
    """bin/claude -> bin/mise, where `mise which claude` prints *real*."""
    mise = tmp_path / "bin" / "mise"
    mise.write_text(f'#!/bin/sh\n[ "$1" = which ] && [ "$2" = claude ] && echo "{real}"\n',
                    encoding="utf-8")
    mise.chmod(0o755)
    shim = tmp_path / "bin" / "claude"
    shim.symlink_to(mise)
    return str(shim)


def _real_claude(tmp_path, payload: bytes = _TABLE):
    real = tmp_path / "installs" / "claude"
    real.parent.mkdir(exist_ok=True)
    real.write_bytes(payload)
    real.chmod(0o755)
    return real


def test_a_mise_shim_is_followed_to_the_real_claude(tmp_path):
    real = _real_claude(tmp_path)
    catalog = mc.discover("claude", claude_binary=_shim(tmp_path, str(real)))
    assert catalog.problem is None
    assert _values(catalog)[0] == "claude-opus-5-5"
    assert catalog.source == "claude CLI built-in model table"


def test_mise_is_asked_about_the_tool_the_shim_stands_for(tmp_path, monkeypatch):
    real = _real_claude(tmp_path)
    shim = _shim(tmp_path, str(real))
    asked = []
    monkeypatch.setattr(mc, "_mise_which", lambda mise, tool: asked.append((mise, tool)) or str(real))
    mc.discover("claude", claude_binary=shim)
    assert asked == [(str(tmp_path / "bin" / "mise"), "claude")]


def test_a_shim_mise_cannot_resolve_is_a_stated_problem(tmp_path):
    catalog = mc.discover("claude", claude_binary=_shim(tmp_path, ""))
    assert catalog.models == ()
    assert "claude is a mise shim and `mise which claude` did not name an executable" in catalog.problem


def test_the_shim_lookup_is_kept_briefly_whether_it_worked_or_not(tmp_path, monkeypatch):
    real = _real_claude(tmp_path)
    shim = _shim(tmp_path, str(real))
    answers = iter([None, str(real)])
    calls = []
    monkeypatch.setattr(mc, "_mise_which", lambda mise, tool: calls.append(tool) or next(answers))
    assert mc.discover("claude", claude_binary=shim).models == ()
    assert mc.discover("claude", claude_binary=shim).models == ()
    assert calls == ["claude"]                       # the failure was not retried at once
    monkeypatch.setattr(mc, "SHIM_LOOKUP_TTL_S", -1)  # expired
    assert _values(mc.discover("claude", claude_binary=shim))
    assert calls == ["claude", "claude"]


def test_an_upgrade_behind_a_cached_shim_lookup_is_still_picked_up(tmp_path):
    real = _real_claude(tmp_path)
    shim = _shim(tmp_path, str(real))
    assert "claude-opus-6" not in _values(mc.discover("claude", claude_binary=shim))
    _real_claude(tmp_path, _TABLE + b'{id:"claude-opus-6",family:"opus",display_name:"Opus 6"}')
    assert _values(mc.discover("claude", claude_binary=shim))[0] == "claude-opus-6"
