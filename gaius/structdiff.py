"""BA-4 structural differ: hashes first, never bodies.

Compares a before and an after snapshot of a set of files or text blobs and
reports each path as added, removed, changed or unchanged, by size and sha256
only. A body is hashed the moment it enters `snapshot()` and is not kept, so
the record cannot carry it. Spec: ansible
drafts/agent-observability-gaps-geap-20260813.md §4 BA-4.

Scrubbed-content cassettes stay DEFERRED (same spec row) until TH-3 scrub
parity is probe-verified: recording raw bodies today builds a secret
warehouse. The digests here are unsalted, so like BA-1's they are an offline
confirmation oracle for low-entropy content and stay on the workstation with
telemetry.db (GEAP §9 ask 6, ratified 2026-10-07).

Library only: no hook or CLI calls this yet.
"""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

DIFF_VERSION = 1
_CHUNK = 1024 * 1024


def _is_digest(value) -> bool:
    return (isinstance(value, str) and len(value) == 64
            and all(c in "0123456789abcdef" for c in value))


def blob_entry(data) -> dict:
    """{size, sha256} of a str (UTF-8) or bytes body. The body is not kept."""
    if isinstance(data, str):
        data = data.encode("utf-8", "surrogatepass")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError(f"blob must be str or bytes, not {type(data).__name__}")
    data = bytes(data)
    return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def file_entry(path) -> dict | None:
    """{size, sha256} of a file, streamed. None when the path does not exist.

    An unreadable file raises: reporting it as unchanged would be a silent zero.
    """
    p = Path(path)
    if not p.exists():
        return None
    h = hashlib.sha256()
    size = 0
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
            size += len(chunk)
    return {"size": size, "sha256": h.hexdigest()}


def _entry(value) -> dict | None:
    if isinstance(value, dict):
        # Already a snapshot entry: pass through, but only in the exact shape.
        if set(value) != {"size", "sha256"} or not _is_digest(value["sha256"]) \
                or not isinstance(value["size"], int) or isinstance(value["size"], bool):
            raise ValueError("snapshot entry must be exactly {size:int, sha256:hex64}")
        return {"size": value["size"], "sha256": value["sha256"]}
    if isinstance(value, os.PathLike):
        return file_entry(value)
    return blob_entry(value)


def snapshot(items) -> dict:
    """path → {size, sha256}. Values may be str, bytes, a Path, or an entry.

    A str value is a body, never a filename; pass a Path to hash a file. A
    Path that does not exist is left out, so it diffs as added or removed
    rather than as unchanged.
    """
    out = {}
    for key, value in dict(items).items():
        entry = _entry(value)
        if entry is not None:
            out[str(key)] = entry
    return out


def diff(before, after) -> dict:
    """Structural diff record. Paths, sizes and sha256 digests only, sorted."""
    b, a = snapshot(before), snapshot(after)
    added = [{"path": k, **a[k]} for k in sorted(a.keys() - b.keys())]
    removed = [{"path": k, **b[k]} for k in sorted(b.keys() - a.keys())]
    changed, unchanged = [], []
    for k in sorted(a.keys() & b.keys()):
        if a[k] == b[k]:
            unchanged.append({"path": k, **a[k]})
        else:
            changed.append({"path": k, "before": dict(b[k]), "after": dict(a[k])})
    return {
        "v": DIFF_VERSION,
        "added": added,
        "removed": removed,
        "changed": changed,
        "unchanged": unchanged,
    }


def has_changes(record: dict) -> bool:
    """True when the record holds any added, removed or changed path."""
    return bool(record.get("added") or record.get("removed") or record.get("changed"))
