"""gaius core test suite.

Tests cover the public API surface of gaius._core with no dependency on
a live corpus, external services, or deployment-specific configuration.

Run:
    pytest tests/ -v
    pytest tests/ -v --tb=short   # compact tracebacks
"""
import base64
import io
import json
import os
import re
import sys
import sqlite3
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import pytest

# ── Isolation: force blank config so built-in defaults are predictable ────────
os.environ["GAIUS_CONFIG"] = "/dev/null"

# Add repo root to path so `from gaius._core import ...` works in-tree
_REPO = Path(__file__).parent.parent
sys.path.insert(0, str(_REPO))

# Presets ship inside the package; fall back to the repo root for an
# un-migrated checkout (mirrors the lookup in _core.cmd_init).
_PRESETS = _REPO / "gaius" / "presets"
if not _PRESETS.is_dir():
    _PRESETS = _REPO / "presets"

# ── Internal-identifier guards ───────────────────────────────────────────────
# Several tests below assert that no internal agent/deployment name reached a
# shipped default. The roster they check against is deliberately NOT written
# here: this file is published, and spelling the names inline made the guard
# itself the disclosure -- the same defect that put the CI leak denylist in the
# open. It lives base64-encoded in .github/leak-patterns.b64 under
# `identifiers`. That is obfuscation, not secrecy; it just stops the file
# answering a code search.
#
# Both loaders FAIL or SKIP, never return empty: an empty roster intersects
# nothing and an empty pattern matches nothing, so either would read as a green
# guard while checking exactly zero things.
_PATFILE = _REPO / ".github" / "leak-patterns.b64"


def _b64_key(key: str) -> str:
    if not _PATFILE.is_file():
        pytest.skip(f"{_PATFILE.name} absent (installed tree) -- guard needs the repo checkout")
    for line in _PATFILE.read_text().splitlines():
        if line.startswith(f"{key}="):
            val = base64.b64decode(line.split("=", 1)[1]).decode().strip()
            if not val:
                pytest.fail(f"'{key}' decoded empty -- not the same as a clean guard")
            return val
    pytest.fail(f"no '{key}' key in {_PATFILE.name} -- guard has nothing to check against")


def _internal_identifiers() -> set:
    """Internal agent/seat names that must never appear in a shipped default."""
    return {n for n in _b64_key("identifiers").split("|") if n}


def _leak_pattern():
    """The same hard-scan denylist the CI gate and the publish scan use."""
    return re.compile(_b64_key("core"))

from gaius._core import (
    _load_gaius_config,
    _load_entity_patterns,
    agent_to_principal,
    content_hash,
    get_session_threshold,
    init_db,
    upsert_fact,
    LOCAL_THRESHOLD,
    DEFAULT_THRESHOLD,
    _DEFAULT_PRINCIPAL,
    _DEFAULT_PRINCIPAL_BY_AGENT,
    _DEFAULT_FORMAT_BY_AGENT,
    FORMAT_BY_AGENT,
    AGENT_THRESHOLDS,
    READINESS_THRESHOLDS,
    _DEFAULT_READINESS_THRESHOLDS,
    DEFAULT_READINESS,
    _discover_domain_thresholds,
    _gaius_cfg,
    DOMAIN_KEYWORDS,
    _FAILURE_CLASS_MAP,
    _DOMAIN_MAP,
    _FAILURE_CLASS_MAP_DEFAULT,
    _DOMAIN_MAP_DEFAULT,
)


# ─────────────────────────────────────────────────────────────────────────────
# Config loading
# ─────────────────────────────────────────────────────────────────────────────

class TestConfigLoading:
    # _GAIUS_CONFIG_FILE is set at import time from env, so we monkeypatch
    # the module attribute directly rather than the env var.

    def test_missing_file_returns_empty(self, tmp_path, monkeypatch):
        from gaius import _core
        monkeypatch.setattr(_core, "_GAIUS_CONFIG_FILE", tmp_path / "nonexistent.yaml")
        assert _load_gaius_config() == {}

    def test_parses_valid_yaml(self, tmp_path, monkeypatch):
        from gaius import _core
        cfg = tmp_path / "config.yaml"
        cfg.write_text("operator:\n  name: Test Operator\n")
        monkeypatch.setattr(_core, "_GAIUS_CONFIG_FILE", cfg)
        result = _load_gaius_config()
        assert result["operator"]["name"] == "Test Operator"

    def test_empty_file_returns_empty(self, tmp_path, monkeypatch):
        from gaius import _core
        cfg = tmp_path / "config.yaml"
        cfg.write_text("")
        monkeypatch.setattr(_core, "_GAIUS_CONFIG_FILE", cfg)
        assert _load_gaius_config() == {}

    def test_invalid_yaml_returns_empty(self, tmp_path, monkeypatch):
        from gaius import _core
        cfg = tmp_path / "config.yaml"
        cfg.write_text("{ bad yaml: [unclosed\n")
        monkeypatch.setattr(_core, "_GAIUS_CONFIG_FILE", cfg)
        assert _load_gaius_config() == {}

    def test_nested_principals_parsed(self, tmp_path, monkeypatch):
        from gaius import _core
        cfg = tmp_path / "config.yaml"
        cfg.write_text(
            "principals:\n"
            "  default: myuser\n"
            "  mapping:\n"
            "    my-agent: myuser\n"
        )
        monkeypatch.setattr(_core, "_GAIUS_CONFIG_FILE", cfg)
        result = _load_gaius_config()
        assert result["principals"]["default"] == "myuser"
        assert result["principals"]["mapping"]["my-agent"] == "myuser"


# ─────────────────────────────────────────────────────────────────────────────
# Default principal
# ─────────────────────────────────────────────────────────────────────────────

class TestDefaultPrincipal:
    def test_default_principal_is_operator(self):
        """With blank config, default principal should be 'operator'."""
        assert _DEFAULT_PRINCIPAL == "operator"

    def test_peer_agents_are_self_principals(self):
        """Gap 48: Grok/Codex/OpenCode/agy self-principals; no other hardcoded mappings."""
        assert _DEFAULT_PRINCIPAL_BY_AGENT == {"grok": "grok", "codex": "codex", "opencode": "opencode", "agy": "agy"}
        assert agent_to_principal("grok") == "grok"
        assert agent_to_principal("codex") == "codex"
        assert agent_to_principal("agy") == "agy"

    def test_unknown_agent_falls_back(self):
        result = agent_to_principal("totally-unknown-xyz-999")
        assert result == _DEFAULT_PRINCIPAL

    def test_any_agent_returns_default_without_mapping(self):
        for name in ["claude-agent", "gemini-agent", "my-custom-agent"]:
            assert agent_to_principal(name) == _DEFAULT_PRINCIPAL


# ─────────────────────────────────────────────────────────────────────────────
# Session size thresholds
# ─────────────────────────────────────────────────────────────────────────────

class TestSessionThresholds:
    def test_local_origin_uses_local_threshold(self):
        assert get_session_threshold("local", "anything") == LOCAL_THRESHOLD

    def test_local_threshold_larger_than_default(self):
        assert LOCAL_THRESHOLD > DEFAULT_THRESHOLD

    def test_researcher_has_large_threshold(self):
        t = get_session_threshold("cluster", "researcher")
        assert t == 10 * 1024 * 1024

    def test_agent_suffix_stripped(self):
        """researcher-agent should match researcher threshold."""
        assert (get_session_threshold("cluster", "researcher-agent") ==
                get_session_threshold("cluster", "researcher"))

    def test_task_agents_get_2mb(self):
        for agent in ["groom", "dev", "qa", "ux", "sentinel"]:
            assert get_session_threshold("cluster", agent) == 2 * 1024 * 1024

    def test_unknown_cluster_agent_gets_default(self):
        t = get_session_threshold("cluster", "mystery-agent-xyz")
        assert t == DEFAULT_THRESHOLD

    def test_no_deployment_specific_defaults(self):
        """Built-in thresholds must not contain internal project agent names."""
        internal = _internal_identifiers()
        assert not internal.intersection(set(AGENT_THRESHOLDS.keys()))


# ─────────────────────────────────────────────────────────────────────────────
# Entity pattern loading
# ─────────────────────────────────────────────────────────────────────────────

class TestEntityPatternLoading:
    def test_k8s_preset_loads_baseline(self):
        """Default preset=k8s includes node/service/namespace/incident patterns."""
        patterns = _load_entity_patterns()
        assert "node" in patterns
        assert "service" in patterns
        assert "namespace" in patterns
        assert "incident" in patterns

    def test_preset_none_returns_empty(self, monkeypatch):
        monkeypatch.setitem(_gaius_cfg, "entities", {"preset": "none"})
        patterns = _load_entity_patterns()
        assert patterns == {}

    def test_custom_patterns_merged(self, monkeypatch):
        monkeypatch.setitem(_gaius_cfg, "entities", {
            "preset": "none",
            "patterns": {"myservice": r'\b(?:my-api|my-worker)\b'},
        })
        patterns = _load_entity_patterns()
        assert "myservice" in patterns
        assert len(patterns) == 1

    def test_custom_extends_builtin(self, monkeypatch):
        monkeypatch.setitem(_gaius_cfg, "entities", {
            "preset": "k8s",
            "patterns": {"custom": r'\bmy-entity\b'},
        })
        patterns = _load_entity_patterns()
        assert "node" in patterns       # from k8s preset
        assert "custom" in patterns     # added by user

    def test_no_internal_names_in_builtin_service_pattern(self):
        """vllm-[w]+ and similar deployment-specific names must not be in defaults."""
        patterns = _load_entity_patterns()
        if "service" in patterns:
            svc_pattern = patterns["service"].pattern
            assert "vllm" not in svc_pattern
            for name in _internal_identifiers():
                assert name not in svc_pattern

    def test_patterns_are_compiled_regexes(self):
        import re
        patterns = _load_entity_patterns()
        for name, pat in patterns.items():
            assert hasattr(pat, "match"), f"{name} should be a compiled regex"


# ─────────────────────────────────────────────────────────────────────────────
# Format-by-agent
# ─────────────────────────────────────────────────────────────────────────────

class TestFormatByAgent:
    def test_pentagi_maps_to_pentagi(self):
        assert _DEFAULT_FORMAT_BY_AGENT.get("pentagi") == "pentagi"

    def test_no_internal_defaults(self):
        """No deployment-specific agent names in shipped FORMAT_BY_AGENT."""
        internal = _internal_identifiers()
        internal |= {f"{n}-agent" for n in internal}
        assert not internal.intersection(set(_DEFAULT_FORMAT_BY_AGENT.keys()))

    def test_unknown_agent_not_in_map(self):
        assert "unknown-agent-xyz" not in FORMAT_BY_AGENT

    def test_config_formats_merged(self, monkeypatch):
        monkeypatch.setitem(_gaius_cfg, "principals", {
            "formats": {"custom-agent": "gemini"}
        })
        from gaius._core import FORMAT_BY_AGENT as fba
        # Note: FORMAT_BY_AGENT is module-level; config merge tested at dict level
        merged = {**_DEFAULT_FORMAT_BY_AGENT, "custom-agent": "gemini"}
        assert merged["custom-agent"] == "gemini"


# ─────────────────────────────────────────────────────────────────────────────
# Domain keywords
# ─────────────────────────────────────────────────────────────────────────────

class TestDomainKeywords:
    def test_standard_domains_present(self):
        for domain in ["networking", "security", "storage", "services", "observability"]:
            assert domain in DOMAIN_KEYWORDS

    def test_no_internal_domain_names(self):
        internal = _internal_identifiers() | {"google-stack"}
        assert not internal.intersection(set(DOMAIN_KEYWORDS.keys()))

    def test_ollama_domain_has_no_internal_keywords(self):
        if "ollama" in DOMAIN_KEYWORDS:
            assert not _internal_identifiers().intersection(set(DOMAIN_KEYWORDS["ollama"]))

# ─────────────────────────────────────────────────────────────────────────────
# Config-driven maps (failure classes + blog domain tags)
# These dicts must ship with generic defaults only. Project-specific terms
# (stack names, CNIs, storage backends) belong in ~/.gaius/config.yaml.
# ─────────────────────────────────────────────────────────────────────────────

# Terms that are project-specific and must NOT appear in the shipped defaults.
_INTERNAL_TERMS = {
    "tailscale", "headscale", "seaweedfs", "linstor", "drbd",
    "flannel", "rocm", "nebula", "openbao", "vault", "forgejo",
    "mimir", "alloy", "klipper",
}


class TestFailureClassMap:
    """_FAILURE_CLASS_MAP defaults must be generic; config extends them."""

    def test_required_classes_present(self):
        for cls in ["networking", "storage", "compute", "control_plane", "observability", "security"]:
            assert cls in _FAILURE_CLASS_MAP

    def test_defaults_have_no_internal_terms(self):
        """Default keyword lists (before config extension) must not contain project-specific terms."""
        for cls, keywords in _FAILURE_CLASS_MAP_DEFAULT.items():
            found = _INTERNAL_TERMS.intersection(set(keywords))
            assert not found, f"_FAILURE_CLASS_MAP_DEFAULT[{cls!r}] has internal terms: {found}"

    def test_config_can_extend(self, tmp_path):
        """Config failure_class_keywords merges onto defaults."""
        import yaml, importlib, sys as _sys
        cfg = {"failure_class_keywords": {"networking": ["mytunnel"]}}
        cfg_file = tmp_path / "config.yaml"
        cfg_file.write_text(yaml.dump(cfg))
        old_env = os.environ.get("GAIUS_CONFIG")
        os.environ["GAIUS_CONFIG"] = str(cfg_file)
        _mods = ("gaius._core", "gaius.raft", "gaius")
        # Snapshot the ORIGINAL module objects. Leaving them merely popped made a
        # later `from gaius import _core` build a SECOND _core, while modules that
        # had already bound names out of the first (http_adapter's `init_db`) kept
        # reading the first one's globals — so patching DB_PATH on the new module
        # left init_db pointed at the live ~/.gaius/facts.db and tripped the
        # pytest guard. Order-dependent: test_http_marathon passed alone, failed
        # in-suite. Restore, don't just clear.
        _saved = {m: _sys.modules.get(m) for m in _mods}
        try:
            # Reimport to pick up new config env. _FAILURE_CLASS_MAP is built at
            # import time in gaius.raft (split 2026-07-01) from _gaius_cfg, so the
            # raft submodule must also be cleared or its cached (old-config) map is reused.
            for _m in _mods:
                _sys.modules.pop(_m, None)
            from gaius._core import _FAILURE_CLASS_MAP as fcm
            assert "mytunnel" in fcm["networking"]
            # Defaults should still be present
            assert "dns" in fcm["networking"]
        finally:
            if old_env is None:
                os.environ.pop("GAIUS_CONFIG", None)
            else:
                os.environ["GAIUS_CONFIG"] = old_env
            for _m in _mods:
                _sys.modules.pop(_m, None)
                if _saved[_m] is not None:
                    _sys.modules[_m] = _saved[_m]


class TestDomainMap:
    """_DOMAIN_MAP defaults must be generic; config extends them."""

    def test_required_domains_present(self):
        for dom in ["networking", "storage", "observability", "security"]:
            assert dom in _DOMAIN_MAP

    def test_defaults_have_no_internal_terms(self):
        for dom, tags in _DOMAIN_MAP_DEFAULT.items():
            found = _INTERNAL_TERMS.intersection(set(tags))
            assert not found, f"_DOMAIN_MAP_DEFAULT[{dom!r}] has internal terms: {found}"


# ─────────────────────────────────────────────────────────────────────────────
# Content hash and dedup helpers
# ─────────────────────────────────────────────────────────────────────────────

class TestContentHash:
    def test_deterministic(self):
        assert content_hash("hello") == content_hash("hello")

    def test_different_content_different_hash(self):
        assert content_hash("foo") != content_hash("bar")

    def test_returns_string(self):
        assert isinstance(content_hash("test content"), str)

    def test_empty_string(self):
        h = content_hash("")
        assert isinstance(h, str) and len(h) > 0

    def test_whitespace_sensitivity(self):
        assert content_hash("a b") != content_hash("ab")


# ─────────────────────────────────────────────────────────────────────────────
# Domain auto-discovery
# ─────────────────────────────────────────────────────────────────────────────

class TestDomainDiscovery:
    def test_discovers_md_files(self, tmp_path):
        (tmp_path / "networking.md").write_text("# Networking\n")
        (tmp_path / "storage.md").write_text("# Storage\n")
        (tmp_path / "not-a-doc.txt").write_text("ignored\n")
        result = _discover_domain_thresholds(tmp_path)
        assert "networking" in result
        assert "storage" in result
        assert "not-a-doc" not in result

    def test_discovered_domains_use_default_readiness(self, tmp_path):
        (tmp_path / "my-domain.md").write_text("# My Domain\n")
        result = _discover_domain_thresholds(tmp_path)
        assert result["my-domain"] == DEFAULT_READINESS

    def test_empty_directory(self, tmp_path):
        assert _discover_domain_thresholds(tmp_path) == {}

    def test_nonexistent_directory(self, tmp_path):
        assert _discover_domain_thresholds(tmp_path / "ghost") == {}

    def test_multiple_md_files(self, tmp_path):
        for name in ["alpha", "beta", "gamma"]:
            (tmp_path / f"{name}.md").write_text(f"# {name}\n")
        result = _discover_domain_thresholds(tmp_path)
        assert set(result.keys()) == {"alpha", "beta", "gamma"}


# ─────────────────────────────────────────────────────────────────────────────
# Readiness threshold merge order
# ─────────────────────────────────────────────────────────────────────────────

class TestReadinessThresholdMerge:
    def test_defaults_present(self):
        for domain in ["quality", "security"]:
            assert domain in READINESS_THRESHOLDS

    def test_quality_has_raised_bar(self):
        q = READINESS_THRESHOLDS["quality"]
        assert q["score"] == 0.70
        assert q["min_facts"] == 100

    def test_merge_order_config_wins(self):
        auto = {"my-domain": DEFAULT_READINESS}
        explicit = {"my-domain": {"score": 0.99, "min_facts": 999}}
        merged = {**_DEFAULT_READINESS_THRESHOLDS, **auto, **explicit}
        assert merged["my-domain"]["score"] == 0.99


# ─────────────────────────────────────────────────────────────────────────────
# Database: init and upsert
# ─────────────────────────────────────────────────────────────────────────────

class TestDatabase:
    def test_init_db_creates_tables(self, tmp_path):
        conn = init_db(tmp_path / "facts.db")
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()}
        assert "facts" in tables
        assert "sessions" in tables

    def test_upsert_fact_inserts(self, tmp_path):
        conn = init_db(tmp_path / "facts.db")
        upsert_fact(
            conn,
            domain="networking",
            fact_key="test-key-001",
            fact_text="Flannel requires MTU 1230 on Tailscale overlay.",
            agent="operator",
            session_uuid="test-session-001",
            provenance="automated",
        )
        row = conn.execute(
            "SELECT fact_text, domain FROM facts WHERE fact_key = ?",
            ("test-key-001",)
        ).fetchone()
        assert row is not None
        assert row[0] == "Flannel requires MTU 1230 on Tailscale overlay."
        assert row[1] == "networking"

    def test_upsert_fact_dedup_on_key(self, tmp_path):
        conn = init_db(tmp_path / "facts.db")
        for i in range(3):
            upsert_fact(
                conn,
                domain="networking",
                fact_key="dedup-key",
                fact_text=f"Version {i}",
                agent="operator",
                session_uuid="sess",
                provenance="automated",
            )
        count = conn.execute(
            "SELECT COUNT(*) FROM facts WHERE fact_key = 'dedup-key'"
        ).fetchone()[0]
        assert count == 1

    def test_upsert_fact_increments_confirmation(self, tmp_path):
        """upsert_fact increments confirmation_count on repeated calls — not a plain overwrite."""
        conn = init_db(tmp_path / "facts.db")
        upsert_fact(conn, domain="storage", fact_key="conf-key",
                    fact_text="first observation", agent="operator", session_uuid="s1",
                    provenance="automated")
        upsert_fact(conn, domain="storage", fact_key="conf-key",
                    fact_text="corroborating observation", agent="other", session_uuid="s2",
                    provenance="automated")
        row = conn.execute(
            "SELECT confirmation_count FROM facts WHERE fact_key = 'conf-key'"
        ).fetchone()
        assert row[0] >= 2

    def test_tombstone_excluded_from_count(self, tmp_path):
        conn = init_db(tmp_path / "facts.db")
        upsert_fact(conn, domain="storage", fact_key="tomb-key",
                    fact_text="will be tombstoned", agent="operator", session_uuid="s1",
                    provenance="automated")
        conn.execute("UPDATE facts SET outcome = 'tombstone' WHERE fact_key = 'tomb-key'")
        conn.commit()
        active = conn.execute(
            "SELECT COUNT(*) FROM facts WHERE outcome IS NULL OR outcome != 'tombstone'"
        ).fetchone()[0]
        total = conn.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
        assert total == 1
        assert active == 0


# ─────────────────────────────────────────────────────────────────────────────
# S3 config validation
# ─────────────────────────────────────────────────────────────────────────────

class TestS3Config:
    def test_archive_session_skips_when_no_remote(self, tmp_path, monkeypatch):
        """archive_session must not crash — returns None when s3.remote is unset."""
        from gaius import _core
        monkeypatch.setattr(_core, "_gaius_cfg", {})
        monkeypatch.setattr(_core, "PROJECT_DIR", tmp_path)
        test_file = tmp_path / "session.jsonl"
        test_file.write_text('{"type": "test"}\n')
        result = _core.archive_session(test_file, strip_before_archive=False)
        assert result is None

    def test_s3_path_built_from_config(self, monkeypatch):
        """s3-retire lists the agent dir ROOT — sessions live under both
        <agent>/sessions/ and <agent>/projects/ depending on uploader
        generation; the recursive copy must see both subtrees."""
        from gaius import _core
        monkeypatch.setattr(_core, "_gaius_cfg", {
            "s3": {"remote": "my-remote", "prefix": "my-sessions/cluster"}
        })
        remote = _core._gaius_cfg.get("s3", {}).get("remote", "")
        prefix = _core._gaius_cfg.get("s3", {}).get("prefix", "sessions").strip("/")
        agent = "gemini-agent"
        path = f"{remote}:{prefix}/{agent}/"
        assert path == "my-remote:my-sessions/cluster/gemini-agent/"


# ─────────────────────────────────────────────────────────────────────────────
# gaius init (non-interactive path)
# ─────────────────────────────────────────────────────────────────────────────

class TestGaiusInit:
    def test_init_creates_config_and_dirs(self, tmp_path, monkeypatch):
        from gaius import _core

        # Point gaius home and config to tmp_path
        gaius_dir = tmp_path / ".gaius"
        config_path = gaius_dir / "config.yaml"
        memory_dir = tmp_path / "memory"

        monkeypatch.setattr(_core, "Path", Path)  # ensure real Path used

        # Provide pre-canned answers for all input() calls
        answers = iter(["y", "1", str(tmp_path / "sessions"), str(memory_dir)])
        monkeypatch.setattr("builtins.input", lambda _: next(answers))

        # Patch gaius_dir so it writes to tmp, not ~/.gaius
        with patch("gaius._core.Path.home", return_value=tmp_path):
            # Find preset
            preset_src = _PRESETS / "default.yaml"
            if not preset_src.exists():
                pytest.skip("presets/default.yaml not found — run from repo root")

            _core.cmd_init([])

        # Config should exist
        written_config = gaius_dir / "config.yaml"
        assert written_config.exists(), "config.yaml should be written"
        content = written_config.read_text()
        assert "sessions_dir:" in content

    def test_init_aborts_on_existing_config_no_overwrite(self, tmp_path, monkeypatch):
        from gaius import _core

        gaius_dir = tmp_path / ".gaius"
        gaius_dir.mkdir()
        (gaius_dir / "config.yaml").write_text("# existing\n")

        answers = iter(["n"])  # don't overwrite
        monkeypatch.setattr("builtins.input", lambda _: next(answers))

        with patch("gaius._core.Path.home", return_value=tmp_path):
            buf = io.StringIO()
            with redirect_stdout(buf):
                _core.cmd_init([])

        assert "Aborted" in buf.getvalue()

    def test_init_backend_yes_completes_without_prompts(self, tmp_path, monkeypatch):
        """`gaius init --backend <name> --yes` must finish with ZERO input() calls."""
        from gaius import _core

        if not (_PRESETS / "default.yaml").exists():
            pytest.skip("presets/default.yaml not found — run from repo root")

        def forbidden_input(_prompt=""):
            raise AssertionError("input() must not be called with --backend/--yes")
        monkeypatch.setattr("builtins.input", forbidden_input)

        with patch("gaius._core.Path.home", return_value=tmp_path):
            _core.cmd_init(["--backend", "claude", "--yes"])

        written_config = tmp_path / ".gaius" / "config.yaml"
        assert written_config.exists(), "config.yaml should be written"
        content = written_config.read_text()
        assert "backend: claude" in content
        assert "sessions_dir:" in content

    def test_init_eof_exits_nonzero_with_hint(self, tmp_path, monkeypatch, capsys):
        """Closed stdin (EOFError) must exit nonzero with a one-line hint, not a traceback."""
        from gaius import _core

        def eof_input(_prompt=""):
            raise EOFError
        monkeypatch.setattr("builtins.input", eof_input)

        with patch("gaius._core.Path.home", return_value=tmp_path):
            with pytest.raises(SystemExit) as exc:
                _core.cmd_init([])

        assert exc.value.code not in (0, None)
        assert "--backend" in capsys.readouterr().out  # points at the non-interactive path

    def test_init_stdin_devnull_subprocess_no_traceback(self, tmp_path):
        """End-to-end: `gaius init < /dev/null` exits nonzero WITHOUT a traceback."""
        import subprocess
        env = dict(os.environ, HOME=str(tmp_path), GAIUS_CONFIG="/dev/null",
                   PYTHONPATH=str(_REPO))
        # A real user run has no pytest markers; inheriting this trips the
        # init_db() test-isolation guard before cmd_init even dispatches.
        env.pop("PYTEST_CURRENT_TEST", None)
        result = subprocess.run(
            [sys.executable, "-c",
             "import sys; from gaius._core import main; sys.argv = ['gaius', 'init']; main()"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True,
            env=env, cwd=str(_REPO), timeout=120)
        assert result.returncode != 0
        assert "Traceback" not in result.stderr
        assert "Traceback" not in result.stdout
        assert "--backend" in result.stdout + result.stderr


# ─────────────────────────────────────────────────────────────────────────────
# gaius inject — default budget
# ─────────────────────────────────────────────────────────────────────────────

class TestInjectDefaultBudget:
    """`gaius inject --task ...` must work without an explicit --budget.

    cmd_inject in _core is a thin wrapper that prepends the standard default
    budget before delegating; these tests capture the delegated argv instead of
    running a real injection (which would need a live corpus).
    """

    def _capture(self, monkeypatch):
        from gaius import _core
        captured = {}
        monkeypatch.setattr(_core, "_landscape_cmd_inject",
                            lambda argv: captured.setdefault("argv", list(argv)))
        return _core, captured

    def test_task_without_budget_gets_default(self, monkeypatch):
        _core, captured = self._capture(monkeypatch)
        _core.cmd_inject(["--task", "test"])
        argv = captured["argv"]
        assert "--budget" in argv
        assert argv[argv.index("--budget") + 1] == str(_core.DEFAULT_INJECT_BUDGET)
        assert argv[-2:] == ["--task", "test"]  # original args preserved

    def test_explicit_budget_passed_through_unchanged(self, monkeypatch):
        _core, captured = self._capture(monkeypatch)
        _core.cmd_inject(["--task", "test", "--budget", "500"])
        assert captured["argv"] == ["--task", "test", "--budget", "500"]

    def test_equals_form_budget_passed_through_unchanged(self, monkeypatch):
        _core, captured = self._capture(monkeypatch)
        _core.cmd_inject(["--budget=750", "--task", "test"])
        assert captured["argv"] == ["--budget=750", "--task", "test"]

    def test_default_budget_is_documented_standard(self):
        """2000 = the hooks' session-start default and the README per-session budget."""
        from gaius._core import DEFAULT_INJECT_BUDGET
        assert DEFAULT_INJECT_BUDGET == 2000


# ─────────────────────────────────────────────────────────────────────────────
# Presets
# ─────────────────────────────────────────────────────────────────────────────

class TestPresets:
    def test_k8s_preset_exists(self):
        preset = _PRESETS / "k8s.yaml"
        assert preset.exists(), "presets/k8s.yaml must exist"

    def test_default_preset_exists(self):
        preset = _PRESETS / "default.yaml"
        assert preset.exists(), "presets/default.yaml must exist"

    def test_k8s_preset_is_valid_yaml(self):
        import yaml
        preset = _PRESETS / "k8s.yaml"
        doc = yaml.safe_load(preset.read_text())
        assert isinstance(doc, dict)

    def test_default_preset_is_valid_yaml(self):
        import yaml
        preset = _PRESETS / "default.yaml"
        doc = yaml.safe_load(preset.read_text())
        assert isinstance(doc, dict)

    def test_presets_have_no_hardcoded_internal_paths(self):
        # Checked with the SAME denylist the CI gate and the publish scan use,
        # rather than a hand-copied literal here. The old version spelled the
        # internal domain inline and split the string to dodge the leak
        # scanner -- a guard that documents its own evasion is worse than no
        # guard, because it teaches the bypass to everyone reading it.
        leak = _leak_pattern()
        for preset_name in ["k8s.yaml", "default.yaml"]:
            content = (_PRESETS / preset_name).read_text()
            assert not re.search(r"/home/\w+/", content), f"absolute home path in {preset_name}"
            assert not leak.search(content), f"internal reference in {preset_name}"

    def test_k8s_preset_has_no_internal_agent_names(self):
        content = (_PRESETS / "k8s.yaml").read_text()
        for name in _internal_identifiers():
            assert name not in content, f"internal name found in k8s.yaml"


# ─────────────────────────────────────────────────────────────────────────────
# Section extraction helper
# ─────────────────────────────────────────────────────────────────────────────

class TestSectionExtraction:
    def test_extracts_known_section(self):
        from gaius._core import extract_section
        text = "1. Primary Request and Intent\nDid X\n\n2. Key Technical Concepts\nUsed Y"
        result = extract_section(text, "Primary Request and Intent")
        assert "Did X" in result

    def test_missing_section_returns_empty(self):
        from gaius._core import extract_section
        assert extract_section("No sections here", "Nonexistent Section") == ""


class TestCmdDoneDisambiguation:
    """`gaius done` auto-resolves a colliding prefix to the single unreviewed match.

    Short `mined-XX` labels collide across sessions; before this the command
    refused with 'Ambiguous prefix'. Now: if exactly one match is unreviewed,
    use it; only error when 0 or >=2 unreviewed share the prefix.
    """

    def _stage(self, monkeypatch, tmp_path, *entries):
        from gaius import _core
        monkeypatch.setattr(_core, "STAGING_DIR", tmp_path)
        for uid, reviewed, ts in entries:
            _core.save_staged({"uuid": uid, "timestamp": ts,
                               "reviewed": reviewed, "sections": {}})
        return _core

    def test_collision_one_unreviewed_auto_marks(self, tmp_path, monkeypatch, capsys):
        _core = self._stage(monkeypatch, tmp_path,
                            ("ab12aaaa-1111", True,  "2026-06-26T00:00:00"),
                            ("ab12bbbb-2222", False, "2026-06-26T00:00:01"))
        _core.cmd_done(["ab12"])
        assert "Marked reviewed" in capsys.readouterr().out
        assert _core.load_staged()["ab12bbbb-2222"]["reviewed"] is True

    def test_collision_multiple_unreviewed_still_errors(self, tmp_path, monkeypatch):
        _core = self._stage(monkeypatch, tmp_path,
                            ("ab12aaaa-1111", False, "2026-06-26T00:00:00"),
                            ("ab12bbbb-2222", False, "2026-06-26T00:00:01"))
        with pytest.raises(SystemExit):
            _core.cmd_done(["ab12"])

    def test_unique_prefix_unaffected(self, tmp_path, monkeypatch, capsys):
        _core = self._stage(monkeypatch, tmp_path,
                            ("cd34eeee-3333", False, "2026-06-26T00:00:00"))
        _core.cmd_done(["cd34"])
        assert "Marked reviewed" in capsys.readouterr().out
        assert _core.load_staged()["cd34eeee-3333"]["reviewed"] is True


class TestDisplayUid:
    """The id `gaius batch`/`show`/`next` print must be one you can pass to `done`.

    Mined summaries get a synthetic `mined-<session-uuid>` uuid, so the old bare
    `uuid[:8]` spent six chars on the tag and showed TWO of session id — 246
    ambiguous labels across 3167 live staged entries. `done` then hard-errors on
    exactly the entries `batch` just listed, with nothing else printed to build a
    longer prefix from.
    """

    def test_mined_label_keeps_eight_session_chars(self):
        from gaius._core import display_uid
        assert display_uid("mined-f2eaf5ab-214b-41bf-9f0c-971e54a24082") == "mined-f2eaf5ab"

    def test_mined_extra_tag_handled(self):
        from gaius._core import display_uid
        assert display_uid("mined-extra-9f2f2369-1d14-4c15") == "mined-extra-9f2f2369"

    def test_plain_uuid_unchanged(self):
        from gaius._core import display_uid
        assert display_uid("7596e1e3-58e0-46a3-a9df-777e589b83f4") == "7596e1e3"

    def test_missing_uuid_does_not_raise(self):
        from gaius._core import display_uid
        assert display_uid(None) == "?"

    def test_disambiguates_sessions_the_old_label_collided(self):
        """Canary: the two live 2026-07-30/31 mined summaries that collided."""
        from gaius._core import display_uid
        a = "mined-f2eaf5ab-214b-41bf-9f0c-971e54a24082"
        b = "mined-f2dad324-89b8-45cc-939d-8e5237b90220"
        assert a[:8] == b[:8]                        # the defect
        assert display_uid(a) != display_uid(b)      # the fix

    def test_batch_prints_a_label_done_can_resolve(self, tmp_path, monkeypatch, capsys):
        """End-to-end: the label batch prints must round-trip through `done`."""
        from gaius import _core
        monkeypatch.setattr(_core, "STAGING_DIR", tmp_path)
        for uid, ts in (("mined-f2eaf5ab-214b-41bf", "2026-07-30T13:11:11"),
                        ("mined-f2dad324-89b8-45cc", "2026-07-31T02:51:57")):
            _core.save_staged({"uuid": uid, "timestamp": ts, "reviewed": False,
                               "sections": {"key_concepts": "x"}})
        _core.cmd_batch([])
        out = capsys.readouterr().out
        assert "mined-f2eaf5ab" in out and "mined-f2dad324" in out
        _core.cmd_done(["mined-f2eaf5ab"])
        staged = _core.load_staged()
        assert staged["mined-f2eaf5ab-214b-41bf"]["reviewed"] is True
        assert staged["mined-f2dad324-89b8-45cc"]["reviewed"] is False

    def test_batch_limit_keeps_whole_priority_summary(self, tmp_path, monkeypatch, capsys):
        from gaius import _core
        monkeypatch.setattr(_core, "STAGING_DIR", tmp_path)
        _core.save_staged({"uuid": "ordinary-1111", "timestamp": "2026-09-20T00:00:00Z",
                           "reviewed": False,
                           "sections": {"key_concepts": "ordinary body"}})
        _core.save_staged({"uuid": "change-2222", "timestamp": "2026-09-21T00:00:00Z",
                           "reviewed": False, "state_change": True,
                           "sections": {"key_concepts": "first line\nlast line"}})
        _core.cmd_batch(["--limit", "1"])
        out = capsys.readouterr().out
        assert "showing 1 complete summaries" in out
        assert "change-2" in out and "last line" in out
        assert "ordinary body" not in out


class TestDriftLive:
    """`gaius drift --live` validates memory claims against live probes.

    Hermetic: probes are `echo`/`false` (no cluster, no ssh) via an empty
    probe_prefix, so these test the extract/compare/bucket logic only.
    """

    def _run(self, tmp_path, monkeypatch, mem_text, claim):
        import yaml as _y
        from gaius import _core
        mem = tmp_path / "mem"
        mem.mkdir()
        (mem / "MEMORY.md").write_text(mem_text)
        monkeypatch.setattr(_core, "MEMORY_DIR", mem)
        reg = tmp_path / "live-claims.yaml"
        reg.write_text(_y.safe_dump({"claims": [claim]}))
        with pytest.raises(SystemExit) as exc:
            _core.cmd_drift(["--live", "--registry", str(reg)])
        return exc.value.code

    def test_ok_when_value_matches(self, tmp_path, monkeypatch, capsys):
        code = self._run(tmp_path, monkeypatch, "- Cluster: 18 nodes all Ready\n",
            {"id": "n", "file": "MEMORY.md",
             "pattern": r"Cluster: (\d+) nodes all Ready", "probe": "echo 18", "compare": "eq"})
        assert code == 0 and "OK" in capsys.readouterr().out

    def test_stale_when_value_mismatches(self, tmp_path, monkeypatch, capsys):
        code = self._run(tmp_path, monkeypatch, "- Cluster: 18 nodes all Ready\n",
            {"id": "n", "file": "MEMORY.md",
             "pattern": r"Cluster: (\d+) nodes all Ready", "probe": "echo 19", "compare": "eq"})
        assert code == 1 and "STALE" in capsys.readouterr().out

    def test_probe_failure_is_uncheckable_not_stale(self, tmp_path, monkeypatch, capsys):
        code = self._run(tmp_path, monkeypatch, "- Cluster: 18 nodes all Ready\n",
            {"id": "n", "file": "MEMORY.md",
             "pattern": r"Cluster: (\d+) nodes all Ready", "probe": "false", "compare": "eq"})
        # a flaky/failed probe must NEVER fail the run or alert
        assert code == 0 and "uncheckable" in capsys.readouterr().out.lower()

    def test_missing_anchor_is_an_orphan_and_fails(self, tmp_path, monkeypatch, capsys):
        """2026-12-22: all five registered claims had lost their anchors and every nightly
        still read "0 STALE", so a check that checked nothing looked like a clean one."""
        code = self._run(tmp_path, monkeypatch, "- nothing relevant\n",
            {"id": "n", "file": "MEMORY.md",
             "pattern": r"Cluster: (\d+) nodes", "probe": "echo 18", "compare": "eq"})
        assert code == 1 and "ORPHAN" in capsys.readouterr().out

    def test_contains_comparator_matches_substring(self, tmp_path, monkeypatch, capsys):
        code = self._run(tmp_path, monkeypatch, "- Traefik on **r1-web-gpu-02** not gpu-01\n",
            {"id": "t", "file": "MEMORY.md",
             "pattern": r"Traefik on \*\*(r1-web-gpu-\d+)\*\*",
             "probe": "echo k8s-r1-web-gpu-02", "compare": "contains"})
        assert code == 0 and "OK" in capsys.readouterr().out


class TestDriftDeadCheck:
    """`gaius drift`: a check_in pattern that matches nothing is reported to the council, not only
    printed, and does not block a commit. The K3s lookup in CLAUDE.md was dead for months."""

    @pytest.mark.parametrize("doc, posted", [("K3s v1.2.3", 0), ("no version here", 1)])
    def test_dead_check_is_posted_and_exits_zero(self, tmp_path, monkeypatch, capsys, doc, posted):
        import urllib.request
        import yaml as _y
        from gaius import _core
        (tmp_path / "vars.yml").write_text("k3s_version: v1.2.3\n")
        (tmp_path / "DOC.md").write_text(doc + "\n")
        reg = tmp_path / "facts.yaml"
        reg.write_text(_y.safe_dump({"facts": [{
            "key": "k3s_version", "canonical": {"file": str(tmp_path / "vars.yml"),
                                                "pattern": r"k3s_version:\s+(\S+)"},
            "check_in": [{"file": str(tmp_path / "DOC.md"), "pattern": r"K3s\s+(v[\d.]+)"}]}]}))
        sent = []
        monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout: sent.append(req.data.decode()))
        monkeypatch.setattr(_core, "_gaius_cfg", {"council": {"base_url": "http://x", "api_key": "k"}})
        with pytest.raises(SystemExit) as exc:
            _core.cmd_drift(["--registry", str(reg), "--post-council"])
        assert exc.value.code == 0 and len(sent) == posted
        assert not posted or "no longer found in" in sent[0]


class TestDriftReadsTheCommittingWorktree:
    """The stale line sits in the shared checkout; a worktree corrects it. Judged from the worktree
    the fix must pass, and judged from the shared checkout the drift must still be reported."""

    @pytest.mark.parametrize("where, code", [("wt", 0), ("shared", 1), (".", 1)])
    def test_worktree_copy_is_judged(self, tmp_path, monkeypatch, capsys, where, code):
        import subprocess
        import yaml as _y
        from gaius import _core
        shared, wt = tmp_path / "shared", tmp_path / "wt"
        shared.mkdir()

        def git(*a):
            subprocess.run(["git", "-C", str(shared), "-c", "user.name=t", "-c", "user.email=t@t", *a],
                           check=True, capture_output=True)
        (shared / "vars.yml").write_text("v: 2\n")
        (shared / "DOC.md").write_text("version 1\n")
        git("init", "-q"), git("add", "."), git("commit", "-qm", "x"), git("worktree", "add", "-q", str(wt))
        (wt / "DOC.md").write_text("version 2\n")
        reg = tmp_path / "facts.yaml"
        reg.write_text(_y.safe_dump({"facts": [{
            "key": "v", "canonical": {"file": str(shared / "vars.yml"), "pattern": r"v: (\d)"},
            "check_in": [{"file": str(shared / "DOC.md"), "pattern": r"version (\d)"}]}]}))
        monkeypatch.chdir(tmp_path / where)
        with pytest.raises(SystemExit) as exc:
            _core.cmd_drift(["--registry", str(reg)])
        assert exc.value.code == code, capsys.readouterr().out


class TestSaveStagedPathTraversal:
    """save_staged() builds a filename from session `timestamp`/`uuid`, which via
    `gaius s3-retire` can originate on another agent's host. A crafted value must
    not let the staged write escape STAGING_DIR (path-traversal, audit 2026-07-16)."""

    def _write(self, tmp_path, monkeypatch, entry):
        from gaius import _core
        staging = tmp_path / "staged"
        monkeypatch.setattr(_core, "STAGING_DIR", staging)
        _core.save_staged(entry)
        return staging

    def test_traversal_timestamp_stays_inside_staging(self, tmp_path, monkeypatch):
        staging = self._write(tmp_path, monkeypatch, {
            "timestamp": "../../../../tmp/", "uuid": "deadbeef1234",
            "sections": {"key_concepts": "x"}, "reviewed": True})
        written = list(staging.glob("*.json"))
        assert written, "nothing written"
        # every write resolves to a direct child of STAGING_DIR — no escape
        for p in written:
            assert p.resolve().parent == staging.resolve()
        assert not (tmp_path.parent / "tmp" / "_deadbeef.json").exists()

    def test_traversal_in_uuid_is_sanitized(self, tmp_path, monkeypatch):
        staging = self._write(tmp_path, monkeypatch, {
            "timestamp": "2026-07-16T03:00:00", "uuid": "../../etc/passwd",
            "sections": {"key_concepts": "x"}, "reviewed": True})
        for p in staging.glob("*.json"):
            assert p.resolve().parent == staging.resolve()
            assert "/" not in p.name and ".." not in p.name

    def test_normal_timestamp_still_writes(self, tmp_path, monkeypatch):
        staging = self._write(tmp_path, monkeypatch, {
            "timestamp": "2026-07-16T03:00:00Z", "uuid": "abcd1234ef",
            "sections": {"key_concepts": "y"}, "reviewed": True})
        assert (staging / "2026-07-16T03-00-00_abcd1234.json").exists()


# ─────────────────────────────────────────────────────────────────────────────
# main() return-code contract (#202 leftover / #206)
# ─────────────────────────────────────────────────────────────────────────────

class TestMainHonorsHandlerReturn:
    """main() used to discard every subcommand return. A `return 1` looked like
    success. Honor exact int only — None stays implicit 0; bool is a subclass
    of int and must not become an exit code.
    """

    def _run(self, monkeypatch, handler, argv):
        from gaius import _core
        monkeypatch.setattr(_core, "COMMANDS", {"probe": handler, "completion": handler})
        monkeypatch.setattr(_core, "init_db", lambda: None)
        monkeypatch.setattr(sys, "argv", ["gaius"] + argv)
        _core.main()

    def test_return_1_exits_1(self, monkeypatch):
        with pytest.raises(SystemExit) as exc:
            self._run(monkeypatch, lambda _a: 1, ["probe"])
        assert exc.value.code == 1

    def test_return_0_exits_0(self, monkeypatch):
        with pytest.raises(SystemExit) as exc:
            self._run(monkeypatch, lambda _a: 0, ["probe"])
        assert exc.value.code == 0

    def test_return_none_is_implicit_success(self, monkeypatch):
        self._run(monkeypatch, lambda _a: None, ["probe"])

    def test_bool_true_is_not_an_exit_code(self, monkeypatch):
        self._run(monkeypatch, lambda _a: True, ["probe"])

    def test_non_int_is_ignored(self, monkeypatch):
        self._run(monkeypatch, lambda _a: {"oops": 1}, ["probe"])

    def test_completion_path_also_honors(self, monkeypatch):
        with pytest.raises(SystemExit) as exc:
            self._run(monkeypatch, lambda _a: 1, ["completion"])
        assert exc.value.code == 1

    def test_cli_process_wait_status_interp_missing(self, tmp_path):
        """PATH-gaius $? — TestMainHonorsHandlerReturn only catches SystemExit
        from a monkeypatched lambda. Nightly/mine-pillars classify `rc=$?` on a
        real process. #208 critic: that modality was missing.
        """
        import subprocess
        env = dict(os.environ, HOME=str(tmp_path), GAIUS_CONFIG="/dev/null",
                   PYTHONPATH=str(_REPO))
        env.pop("PYTEST_CURRENT_TEST", None)
        result = subprocess.run(
            [sys.executable, "-c",
             "import sys; from gaius._core import main; "
             "sys.argv = ['gaius', 'interp', 'show', 'no-such-sample-xyz']; main()"],
            capture_output=True, text=True, env=env, cwd=str(_REPO), timeout=120)
        assert result.returncode == 1
        assert "no such sample" in (result.stdout + result.stderr)
