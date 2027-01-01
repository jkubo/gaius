"""Worker model discovery: ask each vendor's own client what it offers.

No model id is written down in this file. A model shows up in the settings
editor when the vendor ships it to the client we already run:

  grok    ~/.grok/models_cache.json   kept by the grok CLI; `grok models` refreshes it
  codex   ~/.codex/models_cache.json  kept by the codex CLI; `codex debug models` refreshes it
  claude  the claude executable       Claude Code embeds the vendor's model table

The two JSON caches are files the CLIs maintain for themselves. When one is
older than REFRESH_AFTER_S, the CLI is asked for its list once (bounded, and
not retried for REFRESH_RETRY_S), then the file is read.

Claude ships a minified table or a pool of strings in a compiled Bun client.
Both formats are fragile. When mise manages the executable, ask mise for the
real path. If neither format is recognized, the caller shows the catalog's
`problem`. A stale list written here would look exactly like a current one.

Only names and display labels leave this module. The grok cache also carries
per-model api_key / env_key / api_base_url fields; none of them are read.
"""

from __future__ import annotations

import json
import mmap
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, replace
from pathlib import Path

REFRESH_AFTER_S = 6 * 3600
REFRESH_TIMEOUT_S = 10
REFRESH_RETRY_S = 900
SHIM_LOOKUP_TTL_S = 60

# Same shape the settings editor and tessera accept for a --model value.
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
_TRAILING_VERSION = re.compile(r"(\d+(?:\.\d+)*)\s*$")
_SLUG = re.compile(r"^([a-z][a-z0-9]*)-(\d+(?:\.\d+)*)(?:-(.+))?$")
_CLAUDE_ENTRY = re.compile(
    rb'\{"?id"?:"(claude-[a-z0-9.-]+)","?family"?:"([a-z0-9-]+)",'
    rb'"?display_name"?:"([^"]{1,64})"'
)
_CLAUDE_LABEL = re.compile(rb"Claude ([A-Z][a-z]{1,19}) ([0-9]{1,2})\.([0-9]{1,2})(?![0-9]|\.[0-9])")
# Only what a refresh needs; the UI's own environment stays out of a vendor CLI.
_REFRESH_ENV = ("HOME", "PATH", "LANG", "GROK_HOME", "CODEX_HOME", "XDG_CONFIG_HOME")


@dataclass(frozen=True)
class Model:
    value: str                  # what the worker receives as --model
    label: str                  # the vendor's display name
    family: str                 # opus, sonnet, sol, build-fast, ...
    version: tuple[int, ...]    # (5, 5) for "5.5"; () when the id carries none
    latest: bool = False        # newest version in its family


@dataclass(frozen=True)
class Catalog:
    models: tuple[Model, ...] = ()
    source: str = ""            # where the list came from, for the operator
    problem: str | None = None  # why `models` is empty or untrustworthy


# worker -> (stat key, Catalog). One slot per worker, replaced whenever the
# file changes, so it cannot grow.
_MEMO: dict[str, tuple[tuple, Catalog]] = {}
_ATTEMPTED: dict[str, float] = {}
# shim path -> (looked up at, the executable mise named or None); answers and
# failures alike are kept for SHIM_LOOKUP_TTL_S so a hung mise cannot stall a page load.
_SHIMS: dict[str, tuple[float, str | None]] = {}


def _tilde(path: Path) -> str:
    text = str(path)
    home = str(Path.home())
    return "~" + text[len(home):] if text.startswith(home + os.sep) else text


def _stamp(mtime: float) -> str:
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(mtime))


def _version(text: str) -> tuple[int, ...]:
    return tuple(int(part) for part in text.split("."))


def _from_slug(slug: str) -> tuple[str, tuple[int, ...]]:
    """gpt-6.1-sol -> (sol, (6, 1)); grok-4.7 -> (grok, (4, 7)); no version -> (slug, ())."""
    match = _SLUG.match(slug)
    if match is None:
        return slug, ()
    prefix, number, variant = match.groups()
    return (variant or prefix), _version(number)


def _arrange(models: list[Model]) -> tuple[Model, ...]:
    """Families by newest version, then size, then name; versions newest first inside each.

    Size breaks a version tie so a main line (grok: 4.7, 4.6, 4.5) is listed
    ahead of a one-model variant family (build-fast: 4.7).
    """
    unique = {m.value: m for m in models}
    top: dict[str, tuple[int, ...]] = {}
    size: dict[str, int] = {}
    for m in unique.values():
        top[m.family] = max(top.get(m.family, ()), m.version)
        size[m.family] = size.get(m.family, 0) + 1
    families = sorted(top)                       # name order is the last tie-break
    families.sort(key=lambda f: (top[f], size[f]), reverse=True)
    out: list[Model] = []
    for family in families:
        members = sorted((m for m in unique.values() if m.family == family),
                         key=lambda m: m.value)
        members.sort(key=lambda m: m.version, reverse=True)
        out.extend(replace(m, latest=bool(m.version) and m.version == top[family])
                   for m in members)
    return tuple(out)


def _scrubbed_env() -> dict[str, str]:
    return {k: os.environ[k] for k in _REFRESH_ENV if k in os.environ}


def _spawn(argv: list[str]) -> None:
    """The one place a vendor CLI is started. Tests replace this."""
    subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                   stderr=subprocess.DEVNULL, timeout=REFRESH_TIMEOUT_S,
                   check=False, env=_scrubbed_env())


def _mise_which(mise: str, tool: str) -> str | None:
    """The executable `mise which <tool>` names, or None. Tests replace this."""
    try:
        done = subprocess.run([mise, "which", tool], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=REFRESH_TIMEOUT_S,
                              check=False, env=_scrubbed_env())
    except (OSError, subprocess.SubprocessError):
        return None
    named = done.stdout.strip()
    return named if done.returncode == 0 and os.path.isabs(named) else None


def _behind_shim(shim: str, mise: Path) -> Path | None:
    """The executable a mise shim runs, or None when mise cannot say."""
    now = time.monotonic()
    looked = _SHIMS.get(shim)
    if looked is None or now - looked[0] > SHIM_LOOKUP_TTL_S:
        looked = _SHIMS[shim] = (now, _mise_which(str(mise), Path(shim).name))
    return Path(looked[1]).resolve() if looked[1] else None


def _refresh(worker: str, argv: list[str]) -> None:
    now = time.monotonic()
    last = _ATTEMPTED.get(worker)
    if last is not None and now - last < REFRESH_RETRY_S:
        return
    _ATTEMPTED[worker] = now
    try:
        _spawn(argv)
    except (OSError, subprocess.SubprocessError):
        pass  # the file read below reports what is actually on disk


def _is_stale(path: Path) -> bool:
    try:
        return time.time() - path.stat().st_mtime > REFRESH_AFTER_S
    except OSError:
        return True


def _parse_grok(data: object) -> list[Model]:
    table = data.get("models") if isinstance(data, dict) else None
    if not isinstance(table, dict):
        raise ValueError("no models table")
    out: list[Model] = []
    for key, entry in table.items():
        info = entry.get("info") if isinstance(entry, dict) else None
        if not isinstance(info, dict) or info.get("hidden"):
            continue
        slug = info.get("id") if isinstance(info.get("id"), str) else key
        if not isinstance(slug, str) or _SAFE_ID.match(slug) is None:
            continue
        name = info.get("name")
        family, version = _from_slug(slug)
        out.append(Model(slug, name if isinstance(name, str) and name else slug,
                         family, version))
    return out


def _parse_codex(data: object) -> list[Model]:
    table = data.get("models") if isinstance(data, dict) else None
    if not isinstance(table, list):
        raise ValueError("no models list")
    out: list[Model] = []
    for entry in table:
        if not isinstance(entry, dict) or entry.get("visibility") != "list":
            continue  # the vendor marks the rest as not for a picker
        slug = entry.get("slug")
        if not isinstance(slug, str) or _SAFE_ID.match(slug) is None:
            continue
        name = entry.get("display_name")
        family, version = _from_slug(slug)
        out.append(Model(slug, name if isinstance(name, str) and name else slug,
                         family, version))
    return out


def _from_cache(worker: str, path: Path, refresh_argv: list[str] | None, parse) -> Catalog:
    if refresh_argv and _is_stale(path):
        _refresh(worker, refresh_argv)
    try:
        st = path.stat()
    except OSError:
        return Catalog(problem=f"{_tilde(path)} does not exist yet; run {worker} "
                               f"once so it can fetch its model list")
    key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _MEMO.get(worker)
    if cached is not None and cached[0] == key:
        return cached[1]
    try:
        models = parse(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError) as exc:
        catalog = Catalog(problem=f"{_tilde(path)} is unreadable ({type(exc).__name__})")
    else:
        if models:
            catalog = Catalog(_arrange(models),
                              source=f"{worker} model cache, updated {_stamp(st.st_mtime)}")
        else:
            catalog = Catalog(problem=f"{_tilde(path)} lists no models")
    _MEMO[worker] = (key, catalog)
    return catalog


def _claude_pool(mm: mmap.mmap) -> list[tuple[bytes, bytes, bytes]]:
    """Pair display names with versioned IDs in the same packed string pool."""
    if mm.find(b"BunStandalone") < 0:
        return []
    found = []
    for label in _CLAUDE_LABEL.finditer(mm):
        family, major, minor = label.groups()
        ident = b"-".join((b"claude", family.lower(), major, minor))
        # Bun packs literals together without separators. Require the matching
        # ID near its label (the catalog spans a few KiB), never just a name
        # in help text or a prefix of a dated or longer version.
        start = max(0, label.start() - 8192)
        end = min(len(mm), label.end() + 8192)
        pattern = re.compile(re.escape(ident) + rb"(?![0-9.-])")
        if pattern.search(mm, start, end):
            found.append((ident, family.lower(), label.group()))
    return found


def _claude(binary: str | None) -> Catalog:
    resolved = binary if binary and os.path.isabs(binary) else shutil.which(binary or "claude")
    if not resolved:
        return Catalog(problem="the claude executable was not found on PATH")
    path = Path(resolved).resolve()
    if path.name == "mise":  # a version-manager shim: the table is in the tool, not in mise
        behind = _behind_shim(resolved, path)
        if behind is None:
            name = Path(resolved).name
            return Catalog(problem=f"{name} is a mise shim and `mise which {name}` "
                                   f"did not name an executable")
        path = behind
    try:
        st = path.stat()
    except OSError:
        return Catalog(problem=f"the claude executable {path.name} is not readable")
    key = (str(path), st.st_mtime_ns, st.st_size)
    cached = _MEMO.get("claude")
    if cached is not None and cached[0] == key:
        return cached[1]
    try:
        with open(path, "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            found = [m.groups() for m in _CLAUDE_ENTRY.finditer(mm)]
            source = f"{path.name} CLI built-in model table"
            if not found:
                found = _claude_pool(mm)
                source = f"{path.name} CLI packed model names and IDs"
    except (OSError, ValueError) as exc:  # ValueError: an empty file cannot be mapped
        catalog = Catalog(problem=f"could not read {path.name} ({type(exc).__name__})")
    else:
        models = []
        for raw_id, raw_family, raw_name in found:
            ident, family, name = (b.decode("ascii", "replace")
                                   for b in (raw_id, raw_family, raw_name))
            if _SAFE_ID.match(ident) is None:
                continue
            tail = _TRAILING_VERSION.search(name)
            models.append(Model(ident, name, family,
                                _version(tail.group(1)) if tail else ()))
        if models:
            catalog = Catalog(_arrange(models), source=source)
        else:
            catalog = Catalog(problem=f"no model table found in the {path.name} "
                                      f"executable; its format may have changed")
    _MEMO["claude"] = (key, catalog)
    return catalog


def _cli(name: str, *args: str) -> list[str] | None:
    found = shutil.which(name)
    return [found, *args] if found else None


def discover(worker: str, *, claude_binary: str | None = None) -> Catalog:
    """Models the vendor currently offers to *worker*; `problem` is set when none can be read.

    `claude_binary` is the resolved claude executable whose table is read. The
    other workers read their CLI's own cache, found through GROK_HOME /
    CODEX_HOME and then the home directory.
    """
    if worker == "claude":
        return _claude(claude_binary)
    if worker == "grok":
        home = Path(os.environ.get("GROK_HOME") or Path.home() / ".grok")
        return _from_cache("grok", home / "models_cache.json",
                           _cli("grok", "models"), _parse_grok)
    if worker == "codex":
        home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
        return _from_cache("codex", home / "models_cache.json",
                           _cli("codex", "debug", "models"), _parse_codex)
    return Catalog(problem=f"no model discovery is wired for the {worker} worker")
