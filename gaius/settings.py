"""Non-secret user settings.

Loaded from ~/.gaius/settings.json, or the path in GAIUS_SETTINGS when set.
Plain JSON object. Fail-open: missing, unreadable, invalid, or non-object
input becomes {}. Never raises. Never prints to stdout.

This module is stdlib-only (json, os, pathlib). It does not load secrets.
"""

import json
import os
from pathlib import Path

# Module-level cache, same shape as gaius._core._gaius_cfg: load once, reuse.
# Tests call _reset_settings_cache() after swapping GAIUS_SETTINGS.
_settings_cache: dict | None = None


def _settings_path() -> Path:
    override = os.environ.get("GAIUS_SETTINGS")
    if override:
        return Path(override)
    return Path.home() / ".gaius" / "settings.json"


def _reset_settings_cache() -> None:
    """Drop the cached dict so a later load_settings() re-reads from disk."""
    global _settings_cache
    _settings_cache = None


def load_settings() -> dict:
    """Return the settings object, or {} if it cannot be loaded."""
    global _settings_cache
    if _settings_cache is not None:
        return _settings_cache
    data: dict = {}
    try:
        path = _settings_path()
        if path.exists():
            with open(path) as fh:
                loaded = json.load(fh)
            if isinstance(loaded, dict):
                data = loaded
    except Exception:
        data = {}
    _settings_cache = data
    return _settings_cache


def get_setting(key, default=None):
    """Return one setting, or *default* when absent. Never raises."""
    try:
        return load_settings().get(key, default)
    except Exception:
        return default


def control_plane_harness() -> str:
    """Which harness is the tessera manager: "claude", "grok", or "codex".

    Precedence: env TESSERA_CONTROL_PLANE > settings control_plane.harness
    > one unambiguous live harness session > "claude". Values other than
    "claude"/"grok"/"codex" fall back to "claude". Fail-open: a missing
    settings file is the default.
    """
    env = os.environ.get("TESSERA_CONTROL_PLANE")
    if isinstance(env, str) and env.strip():
        raw = env.strip()
    else:
        block = load_settings().get("control_plane")
        h = block.get("harness") if isinstance(block, dict) else None
        if h is None:
            h = get_setting("control_plane.harness")
        if isinstance(h, str) and h.strip():
            raw = h.strip()
        else:
            live = [
                name for name, key in (
                    ("claude", "CLAUDE_CODE_SESSION_ID"),
                    ("grok", "GROK_SESSION_ID"),
                    ("codex", "CODEX_THREAD_ID"),
                )
                if os.environ.get(key)
            ]
            raw = live[0] if len(live) == 1 else "claude"
    if raw in ("claude", "grok", "codex"):
        return raw
    return "claude"
