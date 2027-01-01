"""Settings editor for non-secret gaius settings (loopback by default).

`gaius ui` serves a single-page editor bound to 127.0.0.1 by default. Editor
requests require a URL token or the gaius_ui_token cookie (persisted across
restarts unless --ephemeral). PWA assets are public. Settings are read and
written through gaius.settings (GAIUS_SETTINGS, else ~/.gaius/settings.json).
This module does not load secrets.
"""

from __future__ import annotations

import argparse
import copy
import errno
import html
import importlib.util
import io
import ipaddress
import json
import math
import os
import re
import secrets
import stat
import struct
import sys
import tempfile
import threading
import zlib
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer as HTTPServer
from importlib.machinery import SourceFileLoader
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.error import HTTPError, URLError

from gaius import model_catalog
from gaius.settings import _reset_settings_cache, _settings_path, load_settings

_SETTINGS_LOCK = threading.RLock()


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        return None  # never forward the operator key to a redirected origin

# Declarative schema. Append one entry to add a setting; do not edit HTML.
# Dotted keys map to nested objects via _get_path/_set_path/_del_path.
KNOWN_SETTINGS: list[dict] = [
    {
        "key": "gyre_default",
        "type": "boolean",
        "group": "Control plane",
        "label": "Gyre default",
        "help": (
            "When on, inject appends a control-plane policy block: prefer "
            "delegating mechanical and search work to a worker tier, and treat "
            "worker output as unverified until you inspect the artifacts."
        ),
    },
    {
        "key": "control_plane.harness",
        "type": "enum",
        "choices": ["claude", "grok", "codex"],
        "default": "claude",
        "group": "Control plane",
        "label": "Control plane",
        "help": (
            "Which CLI runs the tessera manager; it sets the seat defaults "
            "(claudeus/grokus/codexus) that tessera stamps on issue/dispatch/vote "
            "rows and the session-id env the manager reads "
            "(CLAUDE_CODE_SESSION_ID, GROK_SESSION_ID, or CODEX_THREAD_ID). "
            "Per-invocation override: TESSERA_CONTROL_PLANE. The baton author "
            "(gaius spin) also follows it."
        ),
    },
    {
        "key": "control_plane.worker_tier_guard",
        "type": "enum",
        "choices": ["deny", "warn", "off"],
        "default": "deny",
        "group": "Control plane",
        "label": "Worker-tier guard",
        "help": (
            "PreToolUse hook gaius-worker-tier-guard on the harness's own "
            "subagent/workflow tools while gyre_default is on. deny blocks the "
            "call and prints the worker-tier recipe; warn allows with a banner; "
            "off disables. A call tagged `claude-tier: verify-panel|"
            "landscape-compaction|operator-directed`, a saved workflow, or a "
            "plugin agent always passes. Log: ~/.gaius/logs/tier-guard.jsonl. "
            "A root-owned install of the guard reads its mode from its root-owned "
            "config instead, once that exists, and ignores this setting."
        ),
    },
    {
        "key": "minting.policy",
        "type": "enum",
        "choices": ["per-mint", "batch"],
        "default": "per-mint",
        "group": "Tessera minting",
        "label": "Minting policy",
        "help": (
            'per-mint: every grant request must enumerate its units. batch: '
            'tessera grant request --units "*" may put a signed WILDCARD scope '
            "in front of your authenticator: tap once, then mint any unit on "
            "that repo/fence until the grant expires. Draw time trusts only "
            "the signed scope, never this setting."
        ),
    },
    {
        "key": "minting.default_ttl_hours",
        "type": "number",
        "min": 0.25,
        "max": 168,
        "step": 0.25,
        "default": 72,
        "group": "Tessera minting",
        "label": "Default TTL (hours)",
        "help": (
            "TTL used when grant request has no --ttl. tessera hard-caps every "
            "grant at 168h including renewals."
        ),
    },
    {
        "key": "harness.worker",
        "type": "enum",
        "default": "grok",
        "group": "Worker",
        "label": "Worker",
        "help": (
            "tessera worker adapter, read from its registry. Open-weight models "
            "run THROUGH the grok CLI via [model.<name>] entries in "
            "~/.grok/config.toml."
        ),
    },
    {
        "key": "harness.model",
        "type": "string",
        "pattern": r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$",
        "maxlength": 128,
        "default": "",
        "group": "Worker",
        "label": "Model",
        "help": (
            "Model passed to the worker as --model. The list comes from each "
            "vendor's own client, so a new release appears without a gaius "
            "change; grok [model.<name>] sections such as qwen38 are listed "
            "too. Empty = the worker default. Per-issue override: tessera "
            "issue --model."
        ),
    },
]

_BIND = "127.0.0.1"
_DEFAULT_PORT = 8790
_EXTRA_PREFIX = "u:"
_MAX_FORM_BYTES = 1 << 20
_UI_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{32,}$")
_UI_TOKEN_NAME = "ui-token"
_COOKIE_NAME = "gaius_ui_token"
_COOKIE_MAX_AGE = 31536000
_APPLE_TOUCH_SIZE = 180

# Single-sign-on acceptance. The editor may be fronted by a reverse proxy that
# performs OAuth and asserts the caller's identity in a header. That header is
# worthless on its own: anything able to reach the bound port can set it. So a
# request is only treated as signed in when it ALSO carries a shared secret that
# only the proxy knows -- that is what distinguishes "came through the proxy"
# from "connected to the port directly". Both must hold, plus an explicit allow
# list; any of the three missing means SSO is off and the token is the only auth.
_PROXY_SECRET_NAME = "ui-proxy-secret"
_SSO_ALLOW_NAME = "ui-sso-allow"
_PROXY_AUTH_HEADER = "X-Gaius-Proxy-Auth"
_SSO_EMAIL_HEADER = "X-Auth-Request-Email"


def _png_chunk(tag: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(tag + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)


def _build_apple_touch_icon() -> bytes:
    """180x180 RGB PNG: dark tile, centred lighter disc. zlib+struct only."""
    size = _APPLE_TOUCH_SIZE
    dark = bytes((0x0B, 0x0F, 0x14))
    light = bytes((0xE6, 0xED, 0xF3))
    cx = cy = size / 2.0
    r2 = 54.0 * 54.0
    rows = []
    for y in range(size):
        buf = bytearray(1 + size * 3)
        buf[0] = 0
        dy = (y + 0.5) - cy
        i = 1
        for x in range(size):
            dx = (x + 0.5) - cx
            pix = light if dx * dx + dy * dy <= r2 else dark
            buf[i : i + 3] = pix
            i += 3
        rows.append(bytes(buf))
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"".join(rows), 9)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


APPLE_TOUCH_ICON_PNG = _build_apple_touch_icon()

_ICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 180 180">'
    b'<rect width="180" height="180" rx="36" fill="#0b0f14"/>'
    b'<circle cx="90" cy="90" r="54" fill="#e6edf3"/>'
    b"</svg>"
)

_MANIFEST = json.dumps(
    {
        "name": "gaius settings",
        "short_name": "gaius",
        "start_url": "./",
        "scope": "./",
        "display": "standalone",
        "background_color": "#0b0f14",
        "theme_color": "#0b0f14",
        "icons": [
            {
                "src": "icon.svg",
                "sizes": "any",
                "type": "image/svg+xml",
                "purpose": "any",
            },
            {
                "src": "apple-touch-icon.png",
                "sizes": "180x180",
                "type": "image/png",
            },
        ],
    },
    separators=(",", ":"),
).encode("utf-8")

_SW_JS = """
const ASSETS = ['icon.svg', 'apple-touch-icon.png', 'manifest.webmanifest'];
self.addEventListener('install', function (event) {
  event.waitUntil(
    caches.open('gaius-ui').then(function (cache) {
      return cache.addAll(ASSETS);
    })
  );
});
self.addEventListener('fetch', function (event) {
  var req = event.request;
  if (req.mode === 'navigate') {
    event.respondWith(fetch(req));
    return;
  }
  var name = new URL(req.url).pathname.split('/').pop();
  if (ASSETS.indexOf(name) === -1) return;
  event.respondWith(
    caches.match(req).then(function (hit) { return hit || fetch(req); })
  );
});
""".strip().encode("utf-8")

_harness_mod = None
_harness_error: str | None = None
_logged_registry_problem: str | None = None

_CSS = """
:root {
  --ink: #1c1915;
  --paper: #f3eee4;
  --panel: #fffaf1;
  --rule: #cbbfa8;
  --muted: #6b6256;
  --accent: #8a3a12;
  --ok: #215c38;
}
* { box-sizing: border-box; }
html { background: var(--paper); color: var(--ink);
  font: 16px/1.45 Palatino, "Palatino Linotype", "Book Antiqua", Georgia, serif; }
body { margin: 0; padding: 2.2rem 1.2rem 3rem; }
main { max-width: 36rem; margin: 0 auto; background: var(--panel);
  border: 1px solid var(--rule); padding: 1.6rem 1.7rem 1.8rem;
  box-shadow: 4px 5px 0 rgba(28, 25, 21, 0.06); }
h1 { font-size: 1.45rem; letter-spacing: 0.02em; margin: 0 0 0.25rem; }
h2 { font-size: 0.95rem; text-transform: uppercase; letter-spacing: 0.12em;
  color: var(--muted); margin: 1.4rem 0 0.7rem; font-weight: 600; }
.path { font: 0.82rem/1.4 ui-monospace, "Cascadia Code", Menlo, monospace;
  color: var(--muted); margin: 0 0 1rem; word-break: break-all; }
.ok { color: var(--ok); margin: 0 0 1rem; }
.field { margin: 0 0 1rem; }
.field label { display: block; }
.help { color: var(--muted); font-size: 0.88rem; margin: 0.3rem 0 0; }
.help.warn { color: var(--accent); font-weight: 600; }
.muted { color: var(--muted); }
code { font-family: ui-monospace, "Cascadia Code", Menlo, monospace; font-size: 0.86em; }
input[type=text], input[type=number], select { width: 100%; margin-top: 0.25rem;
  padding: 0.4rem 0.5rem; border: 1px solid var(--rule); background: var(--paper);
  color: var(--ink); font: 0.9rem/1.3 ui-monospace, "Cascadia Code", Menlo, monospace; }
input[type=checkbox] { margin-right: 0.45rem; }
button { appearance: none; background: var(--accent); color: #f7f1e8;
  border: 0; padding: 0.5rem 1.1rem; font: inherit; letter-spacing: 0.04em;
  cursor: pointer; }
button:disabled { opacity: 0.6; cursor: default; }
""".strip()

_JS = """
(function () {
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('sw.js').catch(function(){});
  var form = document.querySelector("form");
  if (!form) return;
  form.addEventListener("submit", function () {
    var btn = form.querySelector("button[type=submit]");
    if (btn) { btn.disabled = true; btn.textContent = "Saving"; }
  });

  var tokenEl = form.querySelector("input[name=token]");
  var token = (tokenEl && tokenEl.value) || "";
  if (!token) {
    var m = /(?:^|[?&])token=([^&]*)/.exec(location.search);
    token = m ? decodeURIComponent(m[1].replace(/\\+/g, " ")) : "";
  }
  if (!token || !window.fetch) return;

  function entry(item) {
    if (item && typeof item === "object") {
      return {
        value: String(item.value),
        label: String(item.label || item.value),
        group: String(item.group || "")
      };
    }
    return {value: String(item), label: String(item), group: ""};
  }

  function fill(sel, items, current, empty) {
    if (!sel) return;
    var cur = current !== undefined ? current : sel.value;
    sel.innerHTML = "";
    if (empty) {
      var blank = document.createElement("option");
      blank.value = "";
      sel.appendChild(blank);
    }
    var found = !cur;
    var box = sel;
    var boxName = "";
    for (var i = 0; i < items.length; i++) {
      var e = entry(items[i]);
      if (e.group !== boxName) {
        boxName = e.group;
        if (boxName) {
          box = document.createElement("optgroup");
          box.label = boxName;
          sel.appendChild(box);
        } else {
          box = sel;
        }
      }
      var opt = document.createElement("option");
      opt.value = e.value;
      opt.textContent = e.label;
      if (e.value === cur) { opt.selected = true; found = true; }
      box.appendChild(opt);
    }
    if (cur && !found) {
      var unk = document.createElement("option");
      unk.value = cur;
      unk.textContent = cur;
      unk.selected = true;
      unk.disabled = true;
      sel.insertBefore(unk, sel.firstChild);
    }
  }

  function modelInput(current, pattern, maxlength) {
    var el = document.createElement("input");
    el.id = "f-harness.model";
    el.type = "text";
    el.name = "harness.model";
    el.value = current || "";
    if (pattern) el.setAttribute("pattern", pattern);
    if (maxlength) el.setAttribute("maxlength", maxlength);
    return el;
  }

  function modelSelect(items, current) {
    var el = document.createElement("select");
    el.id = "f-harness.model";
    el.name = "harness.model";
    fill(el, items, current || "", true);
    return el;
  }

  fetch('choices?token=' + encodeURIComponent(token), {headers: {Accept: "application/json"}})
    .then(function (r) { return r.ok ? r.json() : Promise.reject(); })
    .then(function (choices) {
      var workerSel = document.getElementById("f-harness.worker");
      var planeSel = document.getElementById("f-control_plane.harness");
      fill(planeSel, choices["control_plane.harness"] || [], undefined, false);
      fill(workerSel, choices["harness.worker"] || [], undefined, false);
      var field = document.getElementById("f-harness.model-field");
      var pattern = field ? field.getAttribute("data-pattern") : "";
      var maxlength = field ? field.getAttribute("data-maxlength") : "";
      function currentModel() {
        var el = document.getElementById("f-harness.model");
        if (el) return el.value;
        return field ? (field.getAttribute("data-current") || "") : "";
      }
      function syncModel() {
        var worker = workerSel ? workerSel.value : "grok";
        var models = ((choices["harness.model"] || {})[worker]) || [];
        var cur = currentModel();
        var notes = document.querySelectorAll(".models-note");
        for (var n = 0; n < notes.length; n++) {
          notes[n].hidden = notes[n].getAttribute("data-worker") !== worker;
        }
        var next = models.length
          ? modelSelect(models, cur)
          : modelInput(cur, pattern, maxlength);
        var old = document.getElementById("f-harness.model");
        if (old) old.parentNode.replaceChild(next, old);
      }
      if (workerSel) workerSel.addEventListener("change", syncModel);
      syncModel();
    })
    .catch(function () {});
})();
""".strip()


def _find_harness_py() -> Path | None:
    """Only the private source tree includes the adjacent worker registry."""
    return None


def _load_harness_mod():
    """Load tessera/harness.py by path (SourceFileLoader). Fail-open to None."""
    global _harness_mod, _harness_error
    if _harness_mod is not None:
        return _harness_mod
    name = "tessera_harness"
    existing = sys.modules.get(name)
    if existing is not None and getattr(existing, "_ADAPTERS", None) is not None:
        _harness_mod = existing
        return existing
    path = _find_harness_py()
    if path is None:
        _harness_error = "tessera/harness.py not found beside the gaius package"
        return None
    try:
        spec = importlib.util.spec_from_loader(
            name, SourceFileLoader(name, str(path)),
        )
        if spec is None or spec.loader is None:
            _harness_error = "tessera/harness.py has no loader"
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
        _harness_mod = mod
        _harness_error = None
        return mod
    except Exception as exc:
        sys.modules.pop(name, None)
        _harness_error = f"tessera/harness.py failed to load ({type(exc).__name__})"
        return None


def _registry() -> tuple[list[str], str | None]:
    """Worker adapter names plus why they are a fallback, if they are.

    The problem is None only when the names really came from tessera's
    ``_ADAPTERS``. Otherwise the list is ``["grok"]`` and the problem says why,
    so the page can show it instead of passing a fallback off as the registry.
    """
    global _logged_registry_problem
    mod = _load_harness_mod()
    if mod is None:
        problem = _harness_error or "tessera/harness.py could not be loaded"
    else:
        adapters = getattr(mod, "_ADAPTERS", None)
        names = (
            [n for n in adapters if isinstance(n, str) and n]
            if isinstance(adapters, dict)
            else []
        )
        if names:
            return sorted(names), None
        problem = "tessera/harness.py registers no worker adapters"
    if problem != _logged_registry_problem:
        _logged_registry_problem = problem
        print(f"gaius ui: worker list is a fallback: {problem}", file=sys.stderr)
    return ["grok"], problem


def _worker_choices() -> list[str]:
    """Registered adapter names from tessera/harness.py ``_ADAPTERS``. Falls back to grok."""
    return _registry()[0]


def _control_plane_choices() -> list[str]:
    for spec in KNOWN_SETTINGS:
        if spec["key"] == "control_plane.harness":
            return list(spec.get("choices") or [])
    return []


def _enum_choices(spec: dict) -> list[str]:
    if spec.get("key") == "harness.worker":
        return _worker_choices()
    return list(spec.get("choices") or [])


def _custom_model_names() -> list[str]:
    mod = _load_harness_mod()
    fn = getattr(mod, "custom_model_names", None) if mod is not None else None
    if fn is None:
        return []
    try:
        names = fn()
    except Exception:
        return []
    if not isinstance(names, list):
        return []
    return [n for n in names if isinstance(n, str) and n]


_logged_catalog_problems: set[str] = set()


def _adapter(worker: str):
    """The adapter class tessera registers for one worker, or None."""
    mod = _load_harness_mod()
    adapters = getattr(mod, "_ADAPTERS", None) if mod is not None else None
    return adapters.get(worker) if isinstance(adapters, dict) else None


def _adapter_binary(worker: str) -> str | None:
    """The executable the registered adapter would run, or None when it has none."""
    cls = _adapter(worker)
    if cls is None:
        return None
    try:
        return str(cls().binary)
    except Exception:
        return None


def _catalog(worker: str) -> model_catalog.Catalog:
    """The models for one worker: the only ones tessera lets it run, or what its vendor offers now.
    A problem is logged once per distinct text."""
    only = getattr(_adapter(worker), "only_models", None)
    if only:
        return model_catalog.Catalog(
            tuple(model_catalog.Model(value, label, "our own server", ()) for value, label in only.items()),
            source="table in tessera, the only ones this worker may run")
    binary = _adapter_binary(worker) if worker == "claude" else None
    catalog = model_catalog.discover(worker, claude_binary=binary)
    if catalog.problem:
        line = f"{worker}: {catalog.problem}"
        if line not in _logged_catalog_problems:
            _logged_catalog_problems.add(line)
            print(f"gaius ui: model list unavailable: {line}", file=sys.stderr)
    return catalog


def _model_label(model: model_catalog.Model) -> str:
    if model.label == model.value:
        return f"{model.value} (latest)" if model.latest else model.value
    tag = f"{model.value}, latest" if model.latest else model.value
    return f"{model.label} ({tag})"


def _models_for_worker(worker: str) -> list[dict[str, str]]:
    """Model choices for one worker: ``{value, label, group}``. Names only, never secrets.

    The vendor's models come from its own client (see gaius.model_catalog), so a
    release appears without a change here. Grok also lists the ``[model.<name>]``
    sections of its config, labelled custom.
    """
    out = [
        {"value": m.value, "label": _model_label(m), "group": m.family.capitalize()}
        for m in _catalog(worker).models
    ]
    if worker == "grok":
        seen = {entry["value"] for entry in out}
        for name in _custom_model_names():
            if name not in seen:
                seen.add(name)
                out.append({
                    "value": name,
                    "label": f"{name} (custom, via grok CLI)",
                    "group": "Custom",
                })
    return out


def _model_notes(shown: str) -> str:
    """Under the Model field: where each worker's list came from, or why it has none.

    One note per worker; the page script shows only the selected worker's.
    """
    notes = []
    for worker in _worker_choices():
        catalog = _catalog(worker)
        if catalog.problem:
            css = "help models-note warn"
            text = f"Model list for {worker} could not be read: {catalog.problem}."
        elif catalog.source:
            css = "help models-note"
            text = f"Models from the {catalog.source}."
        else:
            continue
        hidden = "" if worker == shown else " hidden"
        notes.append(
            f"<p class='{css}' data-worker='{html.escape(worker, quote=True)}'{hidden}>"
            f"{html.escape(text)}</p>"
        )
    return "".join(notes)


def choices_payload() -> dict:
    """JSON body for GET /choices. Three keys; model values never include secrets."""
    workers = _worker_choices()
    models = {name: _models_for_worker(name) for name in workers}
    return {
        "control_plane.harness": _control_plane_choices(),
        "harness.worker": workers,
        "harness.model": models,
    }


def _known_keys() -> set[str]:
    return {spec["key"] for spec in KNOWN_SETTINGS}


def _known_parent_keys() -> set[str]:
    """Top-level (and intermediate) prefixes of dotted known keys.

    ``minting.policy`` makes ``minting`` a parent: it must not be rendered
    as an extra, and extras POST must not replace the whole object.
    """
    parents: set[str] = set()
    for spec in KNOWN_SETTINGS:
        parts = spec["key"].split(".")
        for i in range(1, len(parts)):
            parents.add(".".join(parts[:i]))
    return parents


def _get_path(settings, dotted):
    """Return the value at a dotted path, or None if missing/non-object."""
    cur = settings
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _set_path(settings, dotted, value) -> None:
    """Set a dotted path, creating intermediate dicts.

    A non-dict intermediate is replaced with a new dict.
    """
    parts = dotted.split(".")
    cur = settings
    for part in parts[:-1]:
        if not isinstance(cur, dict):
            return
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    if isinstance(cur, dict):
        cur[parts[-1]] = value


def _del_path(settings, dotted) -> None:
    """Remove a dotted path if present. Missing paths are a no-op."""
    parts = dotted.split(".")
    cur = settings
    for part in parts[:-1]:
        if not isinstance(cur, dict) or part not in cur:
            return
        cur = cur[part]
    if isinstance(cur, dict):
        cur.pop(parts[-1], None)


def _parse_extra(raw: str):
    text = raw.strip()
    if text == "":
        return ""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return raw


def _truthy(raw: str) -> bool:
    return raw.lower() in ("1", "true", "on", "yes")


def _html_number(value) -> str:
    """Render a number for HTML attributes without trailing .0 on integers."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return str(value)
    x = float(value)
    if math.isfinite(x) and x.is_integer():
        return str(int(x))
    return str(value)


def _apply_known(out: dict, spec: dict, raw: str) -> None:
    """Write one known field into *out*, or raise ValueError naming the key."""
    key = spec["key"]
    typ = spec["type"]
    if typ == "boolean":
        _set_path(out, key, _truthy(raw))
        return
    if raw == "":
        _del_path(out, key)
        return
    if typ == "enum":
        choices = _enum_choices(spec)
        if raw not in choices:
            raise ValueError(f"{key}: {raw!r} is not one of {list(choices)}")
        _set_path(out, key, raw)
        return
    if typ == "number":
        try:
            num = float(raw)
        except ValueError:
            raise ValueError(f"{key}: {raw!r} is not a number") from None
        if not math.isfinite(num):
            raise ValueError(f"{key}: {raw!r} is not a number")
        mn = spec.get("min")
        mx = spec.get("max")
        if mn is not None and num < mn:
            raise ValueError(f"{key}: {num} is outside [{mn}, {mx}]")
        if mx is not None and num > mx:
            raise ValueError(f"{key}: {num} is outside [{mn}, {mx}]")
        _set_path(out, key, float(num))
        return
    if typ == "string":
        maxlen = spec.get("maxlength")
        if maxlen is not None and len(raw) > int(maxlen):
            raise ValueError(f"{key}: exceeds maxlength {maxlen}")
        pattern = spec.get("pattern")
        if pattern is not None and re.search(pattern, raw) is None:
            raise ValueError(f"{key}: does not match pattern")
        _set_path(out, key, raw)
        return
    _set_path(out, key, _parse_extra(raw))


def apply_form(current: dict, form: dict[str, list[str]]) -> dict:
    """Merge POSTed fields into a copy of *current*, keeping unknown keys.

    Nested objects are merged: unknown siblings of known dotted keys survive.
    Raises ValueError with a message that names the offending key.
    """
    out = copy.deepcopy(current) if isinstance(current, dict) else {}
    known = {spec["key"]: spec for spec in KNOWN_SETTINGS}
    parents = _known_parent_keys()
    for spec in KNOWN_SETTINGS:
        key = spec["key"]
        values = form.get(key, [])
        raw = values[-1] if values else ""
        _apply_known(out, spec, raw)
    for field, values in form.items():
        if not field.startswith(_EXTRA_PREFIX):
            continue
        orig = field[len(_EXTRA_PREFIX):]
        if orig in known or orig in parents or orig not in current:
            continue
        out[orig] = _parse_extra(values[-1] if values else "")
    return out


def atomic_write_json(path: Path, data: dict) -> None:
    """Write *data* as JSON via a temp file in the same directory, then replace."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".settings-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False, allow_nan=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def tokens_match(provided: str, expected: str) -> bool:
    if not provided or not expected:
        return False
    if not isinstance(provided, str) or not isinstance(expected, str):
        return False
    try:
        return secrets.compare_digest(provided, expected)
    except (TypeError, ValueError):
        return False


def _render_options(choices: list[tuple[str, ...]], shown, *, empty: bool = False) -> str:
    """Build <option> tags. Unknown *shown* is selected+disabled, matching the enum renderer.

    An optional third item names an <optgroup>; consecutive choices that share
    one are wrapped together.
    """
    values = [c[0] for c in choices]
    shown_s = "" if shown is None else str(shown)
    unknown = shown_s != "" and shown_s not in values
    options: list[str] = []
    if unknown:
        shown_esc = html.escape(shown_s, quote=True)
        shown_txt = html.escape(shown_s)
        options.append(
            f"<option value='{shown_esc}' selected disabled>{shown_txt}</option>"
        )
    if empty:
        sel = " selected" if (not unknown and shown_s == "") else ""
        options.append(f"<option value=''{sel}></option>")
    open_group = ""
    for item in choices:
        value, lab = item[0], item[1]
        group = item[2] if len(item) > 2 else ""
        if group != open_group:
            if open_group:
                options.append("</optgroup>")
            if group:
                options.append(f"<optgroup label='{html.escape(str(group), quote=True)}'>")
            open_group = group
        sel = " selected" if (not unknown and shown_s == value) else ""
        v_esc = html.escape(str(value), quote=True)
        l_txt = html.escape(str(lab))
        options.append(f"<option value='{v_esc}'{sel}>{l_txt}</option>")
    if open_group:
        options.append("</optgroup>")
    return "".join(options)


def _render_known(spec: dict, value, settings: dict | None = None) -> str:
    key = spec["key"]
    label = html.escape(spec["label"])
    help_text = html.escape(spec["help"])
    name = html.escape(key, quote=True)
    typ = spec["type"]
    eid = html.escape("f-" + key, quote=True)
    if typ == "boolean":
        checked = " checked" if value else ""
        return (
            f"<div class='field'>"
            f"<label><input type='checkbox' name='{name}' value='true'{checked}> {label}</label>"
            f"<p class='help'>{help_text}</p>"
            f"</div>"
        )
    if typ == "enum":
        problem = None
        if key == "harness.worker":
            choices, problem = _registry()
        else:
            choices = _enum_choices(spec)
        shown = value if value is not None else spec.get("default", "")
        joined = _render_options([(c, c) for c in choices], shown)
        warn = (
            f"<p class='help warn'>Worker list is a fallback, not the registry: "
            f"{html.escape(problem)}.</p>"
            if problem
            else ""
        )
        return (
            f"<div class='field'>"
            f"<label for='{eid}'>{label}</label>"
            f"<select id='{eid}' name='{name}'>{joined}</select>"
            f"<p class='help'>{help_text}</p>"
            f"{warn}"
            f"</div>"
        )
    if typ == "number":
        display = value if value is not None else spec.get("default", "")
        val = html.escape(_html_number(display) if display != "" else "", quote=True)
        attrs = []
        if "min" in spec:
            attrs.append(f"min='{html.escape(_html_number(spec['min']), quote=True)}'")
        if "max" in spec:
            attrs.append(f"max='{html.escape(_html_number(spec['max']), quote=True)}'")
        if "step" in spec:
            attrs.append(f"step='{html.escape(_html_number(spec['step']), quote=True)}'")
        attr_s = (" " + " ".join(attrs)) if attrs else ""
        return (
            f"<div class='field'>"
            f"<label for='{eid}'>{label}</label>"
            f"<input id='{eid}' type='number' name='{name}' value='{val}'{attr_s}>"
            f"<p class='help'>{help_text}</p>"
            f"</div>"
        )
    if typ == "string":
        if value is None:
            raw_val = spec.get("default", "")
            if not isinstance(raw_val, str):
                raw_val = "" if raw_val is None else str(raw_val)
        elif isinstance(value, str):
            raw_val = value
        else:
            raw_val = json.dumps(value, ensure_ascii=False)
        dumped = html.escape(raw_val, quote=True)
        extra_attrs = ""
        pattern = spec.get("pattern")
        if pattern:
            extra_attrs += f" pattern='{html.escape(str(pattern), quote=True)}'"
        maxlength = spec.get("maxlength")
        if maxlength is not None:
            extra_attrs += f" maxlength='{int(maxlength)}'"
        if key == "harness.model":
            worker = _get_path(settings or {}, "harness.worker")
            if not isinstance(worker, str) or not worker:
                worker = "grok"
            models = _models_for_worker(worker)
            field_attrs = (
                f" id='{eid}-field'"
                f" data-pattern='{html.escape(str(pattern or ''), quote=True)}'"
                f" data-maxlength='{html.escape(str(maxlength if maxlength is not None else ''), quote=True)}'"
                f" data-current='{dumped}'"
            )
            notes = _model_notes(worker)
            if models:
                triples = [(m["value"], m["label"], m.get("group", "")) for m in models]
                joined = _render_options(triples, raw_val, empty=True)
                return (
                    f"<div class='field'{field_attrs}>"
                    f"<label for='{eid}'>{label}</label>"
                    f"<select id='{eid}' name='{name}'>{joined}</select>"
                    f"<p class='help'>{help_text}</p>{notes}"
                    f"</div>"
                )
            return (
                f"<div class='field'{field_attrs}>"
                f"<label for='{eid}'>{label}</label>"
                f"<input id='{eid}' type='text' name='{name}' value='{dumped}'{extra_attrs}>"
                f"<p class='help'>{help_text}</p>{notes}"
                f"</div>"
            )
        return (
            f"<div class='field'>"
            f"<label for='{eid}'>{label}</label>"
            f"<input id='{eid}' type='text' name='{name}' value='{dumped}'{extra_attrs}>"
            f"<p class='help'>{help_text}</p>"
            f"</div>"
        )
    dumped = html.escape(
        "" if value is None else (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)),
        quote=True,
    )
    return (
        f"<div class='field'>"
        f"<label for='{eid}'>{label}</label>"
        f"<input id='{eid}' type='text' name='{name}' value='{dumped}'>"
        f"<p class='help'>{help_text}</p>"
        f"</div>"
    )


def _render_extra(key: str, value, idx: int) -> str:
    dumped = html.escape(json.dumps(value, ensure_ascii=False), quote=True)
    label = html.escape(key)
    name = html.escape(_EXTRA_PREFIX + key, quote=True)
    eid = f"e{idx}"
    return (
        f"<div class='field extra'>"
        f"<label for='{eid}'><code>{label}</code></label>"
        f"<input id='{eid}' type='text' name='{name}' value='{dumped}'>"
        f"</div>"
    )


def render_form_fields(settings: dict) -> str:
    parts = ["<section>"]
    last_group = None
    for spec in KNOWN_SETTINGS:
        group = spec.get("group")
        if group and group != last_group:
            parts.append(f"<h2>{html.escape(str(group))}</h2>")
            last_group = group
        parts.append(_render_known(spec, _get_path(settings, spec["key"]), settings))
    parts.append("</section>")
    parents = _known_parent_keys()
    known = _known_keys()
    extras = [
        (k, v) for k, v in settings.items()
        if k not in known and k not in parents
    ]
    parts.append("<section>")
    parts.append("<h2>Other keys</h2>")
    if not extras:
        parts.append("<p class='muted'>None in this file.</p>")
    else:
        parts.append("<p class='help'>Values are JSON. Invalid JSON is stored as a string.</p>")
        for i, (k, v) in enumerate(extras):
            parts.append(_render_extra(k, v, i))
    parts.append("</section>")
    return "\n".join(parts)


def render_page(settings: dict, token: str, saved: bool = False) -> str:
    notice = "<p class='ok'>Saved.</p>" if saved else ""
    tok = html.escape(token, quote=True)
    path = html.escape(str(_settings_path()))
    fields = render_form_fields(settings)
    return (
        "<!DOCTYPE html><html lang='en'><head>"
        "<meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width, initial-scale=1'>"
        "<link rel='manifest' href='manifest.webmanifest'>"
        "<link rel='icon' href='icon.svg' type='image/svg+xml'>"
        "<link rel='apple-touch-icon' href='apple-touch-icon.png'>"
        "<meta name='theme-color' content='#0b0f14'>"
        "<meta name='apple-mobile-web-app-capable' content='yes'>"
        "<meta name='apple-mobile-web-app-title' content='gaius'>"
        f"<title>gaius settings</title><style>{_CSS}</style>"
        "</head><body><main>"
        "<h1>gaius settings</h1>"
        f"<p class='path'>{path}</p>"
        f"{notice}"
        f"<form method='post' action='save?token={tok}' autocomplete='off'>"
        f"<input type='hidden' name='token' value='{tok}'>"
        f"{fields}"
        "<button type='submit'>Save</button>"
        "</form></main>"
        f"<script>{_JS}</script>"
        "</body></html>"
    )


def token_from_path(path: str) -> str:
    values = parse_qs(urlparse(path).query).get("token") or []
    return values[0] if values else ""


class SettingsHandler(BaseHTTPRequestHandler):
    """Single-page editor. Class attribute ``auth_token`` is set by cmd_ui."""

    auth_token = ""
    proxy_secret = ""
    sso_allow = frozenset()
    protocol_version = "HTTP/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("%s - %s\n" % (self.address_string(), fmt % args))

    def _expected(self) -> str:
        return getattr(self, "auth_token", "") or ""

    def _cookie_token(self) -> str:
        raw = self.headers.get("Cookie") or ""
        if not raw:
            return ""
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:
            return ""
        morsel = jar.get(_COOKIE_NAME)
        if morsel is None:
            return ""
        return morsel.value

    def _cookie_path(self) -> str:
        prefix = self.headers.get("X-Forwarded-Prefix") or ""
        if (
            prefix.startswith("/")
            and "\r" not in prefix
            and "\n" not in prefix
            and ";" not in prefix
        ):
            return prefix
        return "/"

    def _token_cookie(self, token: str) -> str:
        parts = [
            f"{_COOKIE_NAME}={token}",
            f"Path={self._cookie_path()}",
            "HttpOnly",
            "SameSite=Strict",
            f"Max-Age={_COOKIE_MAX_AGE}",
        ]
        proto = (self.headers.get("X-Forwarded-Proto") or "").strip().lower()
        if proto == "https":
            parts.append("Secure")
        return "; ".join(parts)

    def _sso_email(self) -> str:
        """Identity proven to have arrived through the trusted auth proxy, else "".

        Requires all three, and fails closed if any is absent: a configured
        shared secret, a matching secret header on the request, and an asserted
        identity that is on the allow list. The secret proves provenance (the
        request traversed the proxy); the header alone proves nothing, since a
        direct caller can forge it.
        """
        secret = getattr(self, "proxy_secret", "") or ""
        allow = getattr(self, "sso_allow", frozenset())
        if not secret or not allow:
            return ""
        if not tokens_match(self.headers.get(_PROXY_AUTH_HEADER) or "", secret):
            return ""
        email = (self.headers.get(_SSO_EMAIL_HEADER) or "").strip().lower()
        if not email or email not in allow:
            return ""
        return email

    def _authorized(self, extra: str = "") -> bool:
        if self._sso_email():
            self._auth_via = "sso"
            return True
        expected = self._expected()
        query = token_from_path(self.path)
        if tokens_match(query, expected):
            self._auth_via = "query"
            return True
        if extra and tokens_match(extra, expected):
            self._auth_via = "query"
            return True
        cookie = self._cookie_token()
        if tokens_match(cookie, expected):
            self._auth_via = "cookie"
            return True
        self._auth_via = ""
        return False

    def _forbid(self) -> None:
        body = b"Forbidden\n"
        self.send_response(403)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _plain(self, status: int, message: str) -> None:
        body = message.encode("utf-8")
        if not body.endswith(b"\n"):
            body += b"\n"
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _html(self, status: int, body: str, extra=None) -> None:
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        if extra:
            for key, value in extra:
                self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _raw(self, status: int, data: bytes, content_type: str, extra=None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        if extra:
            for key, value in extra:
                self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _json(self, status: int, obj) -> None:
        data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str) -> None:
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()

    def _read_form(self) -> dict[str, list[str]] | None:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            self._plain(411, "Length Required")
            return None
        try:
            length = int(raw_len)
        except (TypeError, ValueError):
            self._plain(411, "Length Required")
            return None
        if length < 0:
            self._plain(411, "Length Required")
            return None
        if length > _MAX_FORM_BYTES:
            self._plain(413, "Payload Too Large")
            return None
        raw = self.rfile.read(length) if length > 0 else b""
        query = parse_qs(urlparse(self.path).query, keep_blank_values=True)
        body = parse_qs(raw.decode("utf-8"), keep_blank_values=True)
        merged = dict(query)
        merged.update(body)
        return merged

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/manifest.webmanifest":
            self._raw(200, _MANIFEST, "application/manifest+json")
            return
        if parsed.path == "/icon.svg":
            self._raw(200, _ICON_SVG, "image/svg+xml")
            return
        if parsed.path == "/apple-touch-icon.png":
            self._raw(200, APPLE_TOUCH_ICON_PNG, "image/png")
            return
        if parsed.path == "/sw.js":
            self._raw(
                200,
                _SW_JS,
                "application/javascript",
                extra=(("Cache-Control", "no-store"),),
            )
            return
        if not self._authorized():
            self._forbid()
            return
        if parsed.path == "/choices":
            self._json(200, choices_payload())
            return
        if parsed.path != "/":
            self.send_error(404)
            return
        saved = (parse_qs(parsed.query).get("saved") or [""])[0] == "1"
        query_token = token_from_path(self.path)
        via = getattr(self, "_auth_via", "")
        extra = None
        if via == "sso":
            # Never hand the bearer token to a browser that signed in by SSO.
            # render_page embeds it in the form action and a hidden field, so
            # emitting it here would mint a standing credential that outlives
            # the session AND works directly against the bound port, bypassing
            # the proxy entirely. The empty value is fine: the POST re-presents
            # the same proxy headers, so _authorized passes on the SSO path.
            token = ""
        elif via == "query" and query_token:
            token = query_token
            extra = (("Set-Cookie", self._token_cookie(query_token)),)
        else:
            token = self._expected()
        with _SETTINGS_LOCK:
            _reset_settings_cache()
            page = render_page(load_settings(), token, saved=saved)
        self._html(200, page, extra=extra)

    def do_POST(self):
        form = self._read_form()
        if form is None:
            return
        form_token = (form.get("token") or [""])[0]
        if not self._authorized(form_token):
            self._forbid()
            return
        parsed = urlparse(self.path)
        if parsed.path != "/save":
            self.send_error(404)
            return
        with _SETTINGS_LOCK:
            _reset_settings_cache()
            try:
                merged = apply_form(dict(load_settings()), form)
            except ValueError as exc:
                self._plain(400, str(exc))
                return
            try:
                atomic_write_json(_settings_path(), merged)
            except OSError:
                self.send_error(500, "write failed")
                return
            _reset_settings_cache()
        token = token_from_path(self.path) or form_token
        if getattr(self, "_auth_via", "") in ("cookie", "sso"):
            self._redirect("./?saved=1")
        else:
            self._redirect("./?saved=1&token=" + token)

    def do_HEAD(self):
        self._other()

    def do_PUT(self):
        self._other()

    def do_DELETE(self):
        self._other()

    def do_PATCH(self):
        self._other()

    def do_OPTIONS(self):
        self._other()

    def _other(self):
        if not self._authorized():
            self._forbid()
            return
        self.send_error(405, "Method Not Allowed")


class _FakeRequest:
    """File-like request object so tests can drive the handler without a listener."""

    def __init__(self, incoming: bytes):
        self._incoming = incoming
        self._in = None
        self.outgoing = io.BytesIO()

    def makefile(self, mode, buffering=-1, **kwargs):
        if "r" in mode:
            self._in = io.BytesIO(self._incoming)
            return self._in
        return self.outgoing

    def sendall(self, data):
        self.outgoing.write(data)

    def close(self):
        pass

    def settimeout(self, _timeout):
        pass

    def setsockopt(self, *args):
        pass

    def fileno(self):
        return -1

    def getpeername(self):
        return (_BIND, 0)

    def shutdown(self, _how):
        pass


class _NullServer:
    timeout = None


def dispatch(request: bytes, token: str) -> bytes:
    """Run one HTTP request against SettingsHandler without binding a port."""
    SettingsHandler.auth_token = token
    sock = _FakeRequest(request)
    SettingsHandler(sock, (_BIND, 0), _NullServer())
    return sock.outgoing.getvalue()


def _resolve_bind(text: str) -> str:
    text = text.strip()
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"--bind must be an IP literal, got {text!r}"
        )
    return str(ip)


def _warn_if_exposed(host: str) -> bool:
    if ipaddress.ip_address(host).is_loopback:
        return False
    print(
        f"gaius ui: binding {host} exposes the settings editor beyond loopback; the URL token is the only auth -- keep this on a private network (tailnet), never a public interface",
        file=sys.stderr,
    )
    return True


def _bind_server(port: int, explicit: bool, host: str = _BIND) -> HTTPServer | None:
    """Bind the settings editor. On EADDRINUSE, fail if *explicit* else use port 0."""
    try:
        return HTTPServer((host, port), SettingsHandler)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE:
            raise
        if explicit:
            print(
                f"gaius ui: port {port} is already in use "
                f"(check: ss -ltnp | grep :{port}); pass a different --port",
                file=sys.stderr,
            )
            return None
        print(
            f"gaius ui: default port {port} is in use; bound an ephemeral port instead",
            file=sys.stderr,
        )
        return HTTPServer((host, 0), SettingsHandler)


class UiTokenError(Exception):
    """Token file is unusable; the operator should run ``gaius ui --rotate-token``."""


def _ensure_token_parent(path: Path) -> None:
    parent = path.parent
    if parent.exists():
        return
    parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        os.chmod(parent, 0o700)
    except OSError:
        pass


def _write_token_atomic(path: Path, token: str) -> None:
    _ensure_token_parent(path)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent), prefix=".ui-token-", suffix=".tmp"
    )
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(token)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _write_token_excl(path: Path, token: str) -> None:
    _ensure_token_parent(path)
    fd = os.open(
        os.fspath(path),
        os.O_CREAT | os.O_EXCL | os.O_WRONLY,
        0o600,
    )
    try:
        os.fchmod(fd, 0o600)
        os.write(fd, (token + "\n").encode("utf-8"))
        os.fsync(fd)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    os.close(fd)


def _read_existing_ui_token(path: Path, hint: str = "run gaius ui --rotate-token") -> str:
    if path.is_symlink():
        raise UiTokenError(f"{path} is a symlink; {hint}")
    try:
        st = os.stat(path)
    except FileNotFoundError:
        raise UiTokenError(f"{path} is missing; {hint}") from None
    if st.st_mode & 0o077:
        raise UiTokenError(f"{path} mode grants group/other access; {hint}")
    try:
        content = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        raise UiTokenError(f"{path} content is malformed; {hint}") from None
    if _UI_TOKEN_RE.match(content) is None:
        raise UiTokenError(f"{path} content is malformed; {hint}")
    return content


def resolve_ui_token(path, rotate=False, ephemeral=False) -> str:
    """Return the UI auth token, persisting it unless *ephemeral*.

    *path* is a plain file holding one token line (not the settings file).
    """
    if rotate and ephemeral:
        raise UiTokenError("--rotate-token and --ephemeral cannot be used together")
    if ephemeral:
        return secrets.token_urlsafe(32)
    path = Path(path)
    if rotate:
        token = secrets.token_urlsafe(32)
        _write_token_atomic(path, token)
        return token
    try:
        os.lstat(path)
    except FileNotFoundError:
        token = secrets.token_urlsafe(32)
        try:
            _write_token_excl(path, token)
        except FileExistsError:
            return _read_existing_ui_token(path)
        return token
    return _read_existing_ui_token(path)


def _ui_token_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    env_path = os.environ.get("GAIUS_UI_TOKEN_FILE")
    if env_path:
        return Path(env_path)
    return Path.home() / ".gaius" / _UI_TOKEN_NAME


def _proxy_secret_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    env_path = os.environ.get("GAIUS_UI_PROXY_SECRET_FILE")
    if env_path:
        return Path(env_path)
    return Path.home() / ".gaius" / _PROXY_SECRET_NAME


def _sso_allow_path(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    env_path = os.environ.get("GAIUS_UI_SSO_ALLOW_FILE")
    if env_path:
        return Path(env_path)
    return Path.home() / ".gaius" / _SSO_ALLOW_NAME


def resolve_proxy_secret(path) -> str:
    """Return the shared proxy-provenance secret, minting a 0600 file if absent.

    Same shape and validation as the auth token: the file IS the credential, so
    group/other access, a symlink, or malformed content is refused rather than
    silently downgraded.
    """
    hint = "delete the file and restart to mint a new one"
    path = Path(path)
    try:
        os.lstat(path)
    except FileNotFoundError:
        secret = secrets.token_urlsafe(32)
        try:
            _write_token_excl(path, secret)
        except FileExistsError:
            return _read_existing_ui_token(path, hint)
        return secret
    return _read_existing_ui_token(path, hint)


def read_sso_allow(path) -> frozenset:
    """Identities permitted to sign in via the proxy: one per line, '#' comments.

    A missing file returns the empty set, which keeps SSO switched off. That is
    the fail-closed default: SSO only ever engages once an identity is listed.
    """
    path = Path(path)
    if path.is_symlink():
        raise UiTokenError(f"{path} is a symlink; refusing to read it")
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return frozenset()
    except (OSError, UnicodeDecodeError):
        raise UiTokenError(f"{path} content is malformed") from None
    entries = set()
    for line in raw.splitlines():
        entry = line.split("#", 1)[0].strip().lower()
        if entry:
            entries.add(entry)
    return frozenset(entries)


def cmd_ui(args):
    """Serve the settings editor (loopback by default)."""
    parser = argparse.ArgumentParser(
        prog="gaius ui",
        description=(
            "Edit gaius settings in a local browser (loopback by default). "
            "The URL token IS the auth; the token file is 0600 on purpose."
        ),
    )
    parser.add_argument(
        "--port",
        type=int,
        default=None,
        metavar="PORT",
        help=f"Loopback TCP port (default {_DEFAULT_PORT})",
    )
    parser.add_argument(
        "--bind",
        type=_resolve_bind,
        default=_BIND,
        metavar="ADDR",
        help="IP address to bind (default 127.0.0.1; use a tailnet IP to host on a private network)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--rotate-token",
        action="store_true",
        help="mint a new token and persist it (the token IS the auth; file is 0600 on purpose)",
    )
    mode.add_argument(
        "--ephemeral",
        action="store_true",
        help="mint a one-shot token and never touch the token file",
    )
    parser.add_argument(
        "--token-file",
        metavar="PATH",
        default=None,
        help=(
            "token file path (overrides $GAIUS_UI_TOKEN_FILE; "
            "default ~/.gaius/ui-token). 0600 on purpose: the token IS the auth"
        ),
    )
    parser.add_argument(
        "--proxy-secret-file",
        metavar="PATH",
        default=None,
        help=(
            "shared secret proving a request came through the auth proxy "
            "(overrides $GAIUS_UI_PROXY_SECRET_FILE; default "
            "~/.gaius/ui-proxy-secret). Minted 0600 on first run"
        ),
    )
    parser.add_argument(
        "--sso-allow-file",
        metavar="PATH",
        default=None,
        help=(
            "identities allowed to sign in through the proxy, one per line "
            "(overrides $GAIUS_UI_SSO_ALLOW_FILE; default ~/.gaius/ui-sso-allow). "
            "Absent or empty keeps SSO off and the token as the only auth"
        ),
    )
    ns = parser.parse_args(args)
    if ns.port is not None and (ns.port < 0 or ns.port > 65535):
        parser.error("port must be in 0..65535")
    if ns.ephemeral and os.environ.get("INVOCATION_ID"):
        print(
            "gaius ui: --ephemeral under systemd journald (INVOCATION_ID is set) "
            "has no other token delivery channel; redacting the URL would make "
            "the server unreachable. Run interactively, or omit --ephemeral so "
            "the token is written to the token file.",
            file=sys.stderr,
        )
        return 2
    try:
        token = resolve_ui_token(
            _ui_token_path(ns.token_file),
            rotate=ns.rotate_token,
            ephemeral=ns.ephemeral,
        )
    except UiTokenError as exc:
        print(f"gaius ui: {exc}", file=sys.stderr)
        return 2
    try:
        proxy_secret = resolve_proxy_secret(_proxy_secret_path(ns.proxy_secret_file))
        sso_allow = read_sso_allow(_sso_allow_path(ns.sso_allow_file))
    except UiTokenError as exc:
        print(f"gaius ui: {exc}", file=sys.stderr)
        return 2
    port = ns.port if ns.port is not None else _DEFAULT_PORT
    SettingsHandler.auth_token = token
    SettingsHandler.proxy_secret = proxy_secret
    SettingsHandler.sso_allow = sso_allow
    _warn_if_exposed(ns.bind)
    if sso_allow:
        print(
            f"gaius ui: proxy sign-in armed for {len(sso_allow)} identity(s); "
            f"the proxy must send {_PROXY_AUTH_HEADER} matching "
            f"{_proxy_secret_path(ns.proxy_secret_file)}",
            file=sys.stderr,
        )
    httpd = _bind_server(port, explicit=ns.port is not None, host=ns.bind)
    if httpd is None:
        SettingsHandler.auth_token = ""
        SettingsHandler.proxy_secret = ""
        SettingsHandler.sso_allow = frozenset()
        return 2
    bound_port = httpd.server_address[1]
    bound_host = httpd.server_address[0]
    if ipaddress.ip_address(bound_host).version == 6:
        bound_host = f"[{bound_host}]"
    if os.environ.get("INVOCATION_ID"):
        url = (
            f"http://{bound_host}:{bound_port}/"
            f"?token=<redacted: read {_ui_token_path(ns.token_file)}>"
        )
    else:
        url = f"http://{bound_host}:{bound_port}/?token={token}"
    print(url, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("stopped", file=sys.stderr)
    finally:
        httpd.server_close()
        SettingsHandler.auth_token = ""
    return 0
