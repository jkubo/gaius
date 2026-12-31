"""Concord mail for OpenCode: can a session get it, and starting a parked one.

OpenCode has no hook files. A plugin in its server delivers the notices, and at its start it leaves
`opencode-mail/<pid>` beside concord.db, with the start time of that server in it. No such file with
a living server: nothing would ever show the mail, so `msg send` refuses it.

The session itself only learns that mail waits. Who sent it is in `opencode-notes/<name>`, and the
plugin puts that in when a request leaves for a model server that may have it.
"""
import base64
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

from gaius import _core
from gaius import concord as cc

TIMEOUT_SEC = 10
# The same words are in the plugin.
MAILED = "Agent mail waits for this session. Read it with `gaius concord msg read`."
HELD = "[gaius mail {}: not sent to this model]"


def _started(pid):
    """When this process started, in clock ticks. A pid is used again, a pid with its start is not."""
    try:
        return Path(f"/proc/{int(pid)}/stat").read_text().rpartition(")")[2].split()[19]
    except (OSError, ValueError, IndexError):
        return ""


def servers(conn):
    """The pids of the OpenCode servers that deliver mail."""
    try:
        signs = list((cc._mail_dir(conn).parent / "opencode-mail").iterdir())
    except OSError:
        return set()
    out = set()
    for sign in signs:
        try:
            if sign.read_text().strip() == (_started(sign.name) or None):
                out.add(int(sign.name))
        except (OSError, ValueError):
            continue
    return out


def refusal(conn, sid):
    """Why mail to this session would never be read, or ""."""
    from gaius import retire
    from gaius.parsers import RetireSettingsError, opencode_left_out
    try:
        if opencode_left_out(sid, retire.OPENCODE_DB, _core.DB_PATH):
            return "is an OpenCode session that is left out of agent mail on purpose (retire.exclude_dirs.opencode)"
    except (RetireSettingsError, LookupError) as e:
        return f"is an OpenCode session, and those get no mail now: {e}"
    if not servers(conn):
        return "is an OpenCode session, and no OpenCode server that runs here delivers mail (is the gaius plugin installed?)"
    return ""


def _service():
    """OpenCode's background server as it wrote it down: (pid, url, password)."""
    state = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    d = json.loads((Path(state) / "opencode" / "service.json").read_text())
    if urllib.parse.urlsplit(d["url"]).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError("its background server is not on this machine")
    return int(d["pid"]), d["url"].rstrip("/"), d["password"]


def _call(url, password, method, path, body=None):
    q = urllib.request.Request(url + path, method=method, data=None if body is None else json.dumps(body).encode(), headers={
        "Authorization": "Basic " + base64.b64encode(f"opencode:{password}".encode()).decode(),
        "Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(q, timeout=TIMEOUT_SEC) as r:
        raw = r.read()
    d = json.loads(raw) if raw else {}
    return d.get("data", d) if isinstance(d, dict) else d


def wake(conn, sid, text):
    """Give a parked session one turn with `text`. ("started", "working" or "", and one line that says it)."""
    if not re.fullmatch(r"[\w-]{1,128}", sid, re.ASCII):
        return "", "this is not an OpenCode session id"
    try:
        pid, url, password = _service()
        if pid not in servers(conn):
            return "", "OpenCode's background server does not deliver mail, so it was not asked"
        if sid in _call(url, password, "GET", "/api/session/active"):
            return "working", "already working and sees this at its next step"
        name = uuid.uuid4().hex
        notes = cc._mail_dir(conn).parent / "opencode-notes"
        notes.mkdir(mode=0o700, parents=True, exist_ok=True)
        with open(os.open(notes / name, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600), "w") as f:
            f.write(text)
        _call(url, password, "POST", f"/api/session/{sid}/synthetic",
              {"text": f"{MAILED}\n{HELD.format(name)}", "description": "Concord mail", "metadata": {"source": "gaius-mail"}})
    except (OSError, ValueError, KeyError, TypeError) as e:
        why = f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else str(e)
        return "", f"OpenCode's background server did not start it: {why[:200]}"
    return "started", "started on it"
