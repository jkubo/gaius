"""Optional same-user Unix rank worker. Keep requests out of the cache."""
import argparse
import hashlib
import json
import math
import os
import re
import socket
import sqlite3
import stat
import struct
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from gaius.context_policy import FILTERS, LIMITS, PromptPolicy, depth

_MAX_BYTES = 128 * 1024
_SIGNALS = {"tfidf", "bm25", "cosine", "blend", "phrase", "entity",
            "freshness", "kind", "quality", "review", "domain", "support", "cap_factor"}
_COUNTS = {"pool", "eligible", "below_floor", "no_cosine", "zero_score", "low_priority",
           "policy_filtered", "over_budget", "metadata_filtered", "duplicate", "session_dedup", *FILTERS}


def _path():
    return Path.home() / ".gaius" / "rankd" / "rank.sock"


def _private(path, kind):
    st = path.lstat()
    if not kind(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
        raise PermissionError("private user-owned path required")


def _peer(sock):
    if hasattr(socket, "SO_PEERCRED"):
        info = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        if struct.unpack("3i", info)[1] != os.getuid():
            raise PermissionError("unexpected peer")


def _encode(obj):
    raw = json.dumps(obj, allow_nan=False, separators=(",", ":")).encode()
    if len(raw) > _MAX_BYTES:
        raise ValueError("message too large")
    return raw + b"\n"


def _read(sock, deadline):
    data = bytearray()
    while len(data) <= _MAX_BYTES:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        sock.settimeout(remaining)
        chunk = sock.recv(16384)
        if not chunk:
            break
        data.extend(chunk)
        if data.endswith(b"\n") and len(data) <= _MAX_BYTES + 1:
            obj = json.loads(data)
            if isinstance(obj, dict):
                return obj
            break
    raise ValueError("bad rank message")


def _request(message):
    path = _path()
    _private(path.parent, stat.S_ISDIR)
    _private(path, stat.S_ISSOCK)
    deadline = time.monotonic() + 1.5
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(1.5)
        sock.connect(str(path))
        _peer(sock)
        sock.sendall(_encode(message))
        return _read(sock, deadline)


def _code():
    from gaius import landscape as rank
    h = hashlib.sha256()
    for name in ("landscape", "context_policy", "prompt_scope", "evidence", "facts", "scoring", "snapshot",
                 "extract", "rankd", "_core"):
        h.update(Path(__file__).with_name(name + ".py").read_bytes())
    h.update(repr((rank.INJECT_MIN_PRIORITY, rank.CROSS_AGENT_MULTIPLIER,
                   rank._EMBED_DIM, rank.HAS_SQLITE_VEC, sys.version_info[:3])).encode())
    return h.hexdigest()


def _database():
    from gaius import _core
    st = _core.DB_PATH.stat()
    return [st.st_dev, st.st_ino]


def _number(x):
    return type(x) in (int, float) and math.isfinite(x)


def _validate(request):
    from gaius.landscape import _EMBED_DIM, has_credential
    opts, vec = request["options"], request["vector"]
    if (not isinstance(opts, dict)
            or set(opts) - {"context_policy"} != {"task", "seen", "budget", "cap", "limit", "policy"}
            or opts.get("context_policy", "classic") not in tuple(LIMITS)
            or not isinstance(opts["task"], str) or len(opts["task"]) > 4096
            or has_credential(opts["task"])
            or type(opts["budget"]) is not int or opts["budget"] < 0
            or type(opts["limit"]) is not int
            or not 1 <= opts["limit"] <= depth(opts.get("context_policy", "classic"), opts["task"])[0]
            or opts["policy"] not in ("standard", "uncontested", "checked")
            or (opts.get("context_policy", "classic") != "classic" and opts["policy"] == "standard")
            or (opts["cap"] is not None and not _number(opts["cap"]))
            or not isinstance(opts["seen"], list) or len(opts["seen"]) > 512
            or not all(re.fullmatch(r"corpus:[a-f0-9]{16}", k) for k in opts["seen"])
            or (vec is not None and (not isinstance(vec, list) or len(vec) != _EMBED_DIM
                or not all(_number(v) and -1 <= v <= 1 for v in vec)))):
        raise ValueError("invalid options")
    return dict(opts, seen=set(opts["seen"])), vec


def _rank(request, cache, snap, code):
    from gaius.landscape import _rank_facts
    if request["code"] != code or request["database"] != _database():
        return {"state": "incompatible"}
    opts, vector = _validate(request)
    sims = snap.similarities(vector) if vector else {}
    selected, counts = _rank_facts(snap.entries, sims, **opts, snapshot=snap)
    if not cache.valid(snap):
        return {"state": "stale"}
    # Neither fact contents nor provenance cross the socket.
    rows = [{"id": item["entry"]["fact_id"], "signals": item["signals"],
             "score": item["score"], "priority": item["priority"], "tokens": item["tokens"]}
            for item in selected]
    return {"state": "warm", "rows": rows, "counts": counts, "screened": snap.screened}


def _restore(conn, reply, opts):
    from gaius.landscape import (INJECT_MIN_PRIORITY, below_semantic_floor,
                                 _admitted, _corpus_entries, _corpus_key, _displayable,
                                 _fact_text, estimate_tokens, evidence_label)
    rows = reply["rows"]
    counts = reply["counts"]
    name = opts.get("context_policy", "classic")
    prompt = PromptPolicy(name, opts["task"]) if name != "classic" else None
    if (not isinstance(rows, list) or len(rows) > min(opts["limit"], prompt.scope.limit if prompt else LIMITS[name])
            or not isinstance(counts, dict) or not counts.keys() <= _COUNTS
            or not all(type(n) is int and n >= 0 for n in [*counts.values(), reply["screened"]])):
        raise ValueError("invalid report")
    ids = [r["id"] for r in rows]
    if not all(type(i) is int for i in ids) or len(set(ids)) != len(ids):
        raise ValueError("invalid selection")
    entries = {r["fact_id"]: r for r in _corpus_entries(conn, None, None, ids=ids)}
    result, seen = [], set(opts["seen"])
    now = datetime.now(timezone.utc)
    budget = opts["budget"]
    for r in rows:
        entry, signals = entries[r["id"]], r["signals"]
        text = _fact_text(entry)
        key = _corpus_key(text)
        tokens = estimate_tokens(text)
        if (not _displayable(entry) or not _admitted(opts["policy"], entry["fact"], now)
                or key in seen or r["tokens"] != tokens or tokens > budget
                or not _number(r["score"]) or not _number(r["priority"])
                or r["score"] <= 0 or r["priority"] != r["score"] / tokens
                or r["priority"] < INJECT_MIN_PRIORITY or set(signals) != _SIGNALS
                or below_semantic_floor(signals["cosine"])
                or any(not _number(v) for k, v in signals.items() if k != "cosine" or v is not None)):
            raise ValueError("inconsistent cached row")
        strength = None
        if prompt:
            strength = prompt.assess(entry["fact"], signals["cosine"], now)
            if not prompt.admits_slot(strength, r["priority"], entry["fact"]["fact_text"]):
                raise ValueError("inconsistent context selection")
        result.append(dict(entry=entry, text=text, evidence=evidence_label(entry["fact"], now),
                           tokens=tokens, score=r["score"], priority=r["priority"], strength=strength,
                           signals=signals, in_bootstrap=False))
        seen.add(key)
        budget -= tokens
    if prompt and prompt.scope.controls and result:
        repeats = counts.get("session_dedup", 0)
        if (len(result) + repeats != len(prompt.scope.controls)
                or repeats > len(opts["seen"]) or len(result) + repeats > opts["limit"]):
            raise ValueError("incomplete cached controls")
    return result


def cached_rank(conn, vector, opts, audit):
    """None means retry direct. An empty list is a successful abstention."""
    try:
        if not _path().exists():
            return None
        version = conn.execute("PRAGMA data_version").fetchone()[0]
        db = _database()
        reply = _request(dict(code=_code(), database=db, vector=vector, expires=time.monotonic() + 1.5,
                              options=dict(opts, seen=sorted(opts["seen"]))))
        if reply["state"] in ("stale", "incompatible", "unavailable"):
            audit["fallback"] = reply["state"]
            return None
        if reply["state"] != "warm":
            raise ValueError("unknown response")
        result = _restore(conn, reply, opts)
        if db != _database() or version != conn.execute("PRAGMA data_version").fetchone()[0]:
            audit["fallback"] = "changed"
            return None
        audit.update(path="warm", counts=reply["counts"], screened=reply["screened"])
        return result
    except Exception:
        audit["fallback"] = "worker_error"
        return None


def _handle(client, cache, snap, code, hits, loads):
    _peer(client)
    request = _read(client, time.monotonic() + 1.0)
    if request == {"status": True}:
        ready = cache.valid(snap)
        reply = dict(state="warm" if ready else "unavailable",
                     hits=hits, loads=loads, entries=len(snap.entries) if ready else 0)
    elif not _number(request["expires"]) or request["expires"] <= time.monotonic():
        return 0
    elif cache.valid(snap):
        reply = _rank(request, cache, snap, code)
    else:
        reply = {"state": "stale"}
    client.sendall(_encode(reply))
    return int("rows" in reply)


def _serve(idle):
    import fcntl
    from gaius.snapshot import CorpusCache
    code = _code()
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _private(path.parent, stat.S_ISDIR)
    with socket.socket(socket.AF_UNIX) as server:
        lock = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if path.exists():
                _private(path, stat.S_ISSOCK)
                path.unlink()
            server.bind(str(path))
            path.chmod(0o600)
            stamp = path.lstat().st_ino
            cache = CorpusCache()
            try:
                snap, hits, loads = None, 0, 0
                deadline = time.monotonic() + idle
                server.listen(4)
                while True:
                    if not cache.valid(snap):
                        snap = None  # free the old corpus before allocating its replacement
                        try:
                            snap = cache.warm()
                            loads += 1
                        except (OSError, sqlite3.Error, ValueError):
                            snap = None
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return
                    server.settimeout(remaining)
                    try:
                        client, _ = server.accept()
                    except TimeoutError:
                        return
                    # An editable install changes under a running worker, which can then
                    # only answer "incompatible". Finish this request and leave, so the
                    # supervisor starts the new code.
                    replaced = _code() != code
                    with client:
                        try:
                            hits += _handle(client, cache, snap, code, hits, loads)
                            deadline = time.monotonic() + idle
                        except Exception:
                            pass  # Never log a request, even a malformed one.
                    if replaced:
                        return
            finally:
                cache.close()
                if path.exists() and path.lstat().st_ino == stamp:
                    path.unlink()
        finally:
            os.close(lock)


def cmd_rankd(args):
    """Operate the optional local, read-only corpus rank cache."""
    parser = argparse.ArgumentParser(prog="gaius rankd", description=cmd_rankd.__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="Run in the foreground")
    serve.add_argument("--idle-seconds", type=int, default=900)
    commands.add_parser("status").add_argument("--json", action="store_true")
    opts = parser.parse_args(args)
    if opts.command == "serve":
        if not 1 <= opts.idle_seconds <= 86400:
            parser.error("--idle-seconds must be between 1 and 86400")
        try:
            _serve(opts.idle_seconds)
        except KeyboardInterrupt:
            pass
        except (ImportError, AttributeError, OSError):
            print("Cannot start local rank worker. Check permissions and existing workers.", file=sys.stderr)
            return 1
        return 0
    try:
        result = _request({"status": True})
    except (AttributeError, OSError, ValueError):
        result = {"state": "offline"}
    print(json.dumps(result) if opts.json else "  ".join(f"{k}={v}" for k, v in result.items()))
    return 0 if result.get("state") == "warm" else 1
