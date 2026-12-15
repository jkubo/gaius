"""gaius.memorybench_bridge — expose gaius retrieval to supermemoryai/memorybench.

memorybench (MIT, TypeScript) drives every provider through five async methods:
initialize / ingest / awaitIndexing / search / clear. gaius is a Python CLI, so
this module is the wire between them: newline-delimited JSON in on stdin, one
JSON object out on stdout, one line per request.

    $ gaius memorybench serve
    {"op":"ingest","containerTag":"lme_q1","sessions":[...]}
    {"ok":true,"documentIds":["lme_q1#0",...]}
    {"op":"search","containerTag":"lme_q1","query":"where does Alex work?","limit":10}
    {"ok":true,"results":[{"id":"...","text":"...","score":0.83}],"tokens":412}

WHY `serve` AND NOT ONE PROCESS PER CALL
    A cold `gaius` invocation pays ~300ms of Python + model import. Billed
    per-search that would show up as gaius's retrieval latency, which is a lie
    in both directions: it is not what the hook path costs (the embed daemon is
    warm there), and it would drown the 8ms number the ranking actually takes.
    `serve` is spawned once by the provider and kept hot, which is the honest
    analogue of how gaius runs in production.

WHY IT REUSES benchmarks/bench_longmemeval.py
    That harness already indexes units and ranks them through the REAL gaius
    functions (`_chunk_text`, `compute_entry_tfidf_score`, `bm25_score`, and the
    0.3-tfidf/0.7-bm25 → 0.4-keyword/0.6-cosine blend with the 0.3 cosine
    floor). Reimplementing the ranking here would produce a benchmark that
    measures a lookalike instead of gaius. If the inject path's ranking changes,
    both this bridge and the internal benchmark must move together — that is the
    point.

SCOPE / HONESTY
    This measures gaius's RETRIEVAL, which is what memorybench's search phase
    scores. It does NOT run gaius's extraction pipeline: benchmark sessions
    arrive as conversation turns, and `gaius retire` mines Claude/Grok session
    JSONL, not arbitrary transcripts. Turns are chunked and indexed directly,
    matching the `turn` granularity gaius's own LongMemEval-S numbers are
    reported at. A future ingest that ran the real extractor would be a
    different (and lower-recall, higher-compression) measurement — do not
    conflate the two.
"""
from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path

BRIDGE_DIR = Path.home() / ".gaius" / "memorybench"
_PROTOCOL_VERSION = 1


def _bench_module():
    """Import benchmarks/bench_longmemeval.py by path.

    It is a script, not a package member, so it is not importable by name.
    Loading it here (rather than copying its ranking) is deliberate — see the
    module docstring.
    """
    import importlib.util
    root = Path(__file__).resolve().parent.parent
    path = root / "benchmarks" / "bench_longmemeval.py"
    if not path.exists():
        raise FileNotFoundError(
            f"bench_longmemeval.py not found at {path} — the memorybench bridge "
            "reuses its ranking and cannot run without it"
        )
    spec = importlib.util.spec_from_file_location("_gaius_bench_lme", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _tag_dir(tag: str) -> Path:
    """Container directory. Tag is sanitised — it arrives from the harness."""
    safe = "".join(c for c in str(tag) if c.isalnum() or c in "-_.")[:120]
    if not safe:
        raise ValueError("containerTag must contain at least one [A-Za-z0-9-_.] character")
    return BRIDGE_DIR / safe


class _Store:
    """One container's units + vectors. Kept in memory, mirrored to disk.

    `units` are 3-tuples `(unit_key, session_id, text)` — the exact shape
    bench_longmemeval's `rank_hybrid`/`rank_semantic` expect. They are stored as
    tuples rather than dicts specifically so they can be handed to those
    functions unmodified; converting here would be the first step toward a
    lookalike ranker. `vecs` is a list of np.float32 arrays (embed_batch's
    return shape), index-aligned to `units`.

    Disk mirroring exists so `ingest` and `search` can be separate memorybench
    phases (or separate runs with --data-source) without re-embedding.
    """

    def __init__(self, tag: str):
        self.tag = tag
        self.dir = _tag_dir(tag)
        self.units: list[tuple] = []
        self.vecs: list | None = None
        self._loaded = False

    def load(self):
        if self._loaded:
            return
        self._loaded = True
        u = self.dir / "units.jsonl"
        v = self.dir / "vecs.npy"
        if u.exists():
            self.units = [tuple(json.loads(ln))
                          for ln in u.read_text().splitlines() if ln.strip()]
        if v.exists():
            import numpy as np
            self.vecs = list(np.load(v))

    def save(self):
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "units.jsonl").write_text(
            "".join(json.dumps(list(x), ensure_ascii=False) + "\n" for x in self.units)
        )
        if self.vecs:
            import numpy as np
            np.save(self.dir / "vecs.npy", np.stack(self.vecs))

    def clear(self):
        self.units, self.vecs, self._loaded = [], None, True
        if self.dir.exists():
            shutil.rmtree(self.dir)


_STORES: dict[str, _Store] = {}


def _store(tag: str) -> _Store:
    if tag not in _STORES:
        _STORES[tag] = _Store(tag)
    _STORES[tag].load()
    return _STORES[tag]


# ── operations ───────────────────────────────────────────────────────────────

def op_ingest(bench, req: dict) -> dict:
    """Index unified sessions as retrievable units.

    memorybench hands us UnifiedSession[] — {sessionId, messages:[{role,content}]}.
    Each turn becomes one unit, chunked through gaius's own `_chunk_text` so the
    256-token cap is respected exactly as it is on the real write path.
    """
    from gaius import _core

    st = _store(req["containerTag"])
    sessions = req.get("sessions") or []
    doc_ids: list[str] = []

    for s in sessions:
        sid = str(s.get("sessionId") or f"s{len(doc_ids)}")
        for ti, m in enumerate(s.get("messages") or []):
            content = (m.get("content") or "").strip()
            if not content:
                continue
            # Same "role: content" framing bench_longmemeval.turn_text uses, so a
            # unit indexed here is byte-identical to one indexed by the internal
            # harness — the two numbers stay comparable.
            role = m.get("role") or "user"
            for ci, chunk in enumerate(_core._chunk_text(f"{role}: {content}")):
                uid = f"{sid}#t{ti}c{ci}"
                st.units.append((uid, sid, chunk))
                doc_ids.append(uid)

    if st.units:
        st.vecs = bench.embed_batch([u[2] for u in st.units])
    st.save()
    return {"ok": True, "documentIds": doc_ids, "units": len(st.units)}


def op_search(bench, req: dict) -> dict:
    """Rank units for a query through gaius's real hybrid blend."""
    from gaius import _core

    st = _store(req["containerTag"])
    if not st.units:
        return {"ok": True, "results": [], "tokens": 0}

    query = req.get("query") or ""
    limit = int(req.get("limit") or 10)
    mode = req.get("mode") or "hybrid"

    qv = bench.embed_batch([query])[0]
    if mode == "semantic":
        ranked = bench.rank_semantic(st.units, st.vecs, qv)
    else:
        ranked = bench.rank_hybrid(_core, st.units, st.vecs, query, qv)

    # rank_hybrid/rank_semantic return units in rank order and DO NOT expose the
    # score. Rather than recompute one (which would drift from the real ranker
    # the moment inject's blend changes), rank is reported directly. memorybench
    # types a search result as `unknown[]` and only feeds it to the answering
    # model, so no score is required by the contract.
    results = []
    tokens = 0
    for rank, (uid, sid, text) in enumerate(ranked[:limit]):
        tokens += _core.estimate_tokens(text)
        results.append({"id": uid, "sessionId": sid, "text": text, "rank": rank})

    # `tokens` is the context cost of this result set. memorybench's MemScore
    # reports context tokens alongside accuracy and latency; gaius's own
    # bench_inject does not yet, which is the gap this closes from the outside.
    return {"ok": True, "results": results, "tokens": tokens}


def op_clear(bench, req: dict) -> dict:
    _store(req["containerTag"]).clear()
    _STORES.pop(req["containerTag"], None)
    return {"ok": True}


def op_stats(bench, req: dict) -> dict:
    st = _store(req["containerTag"])
    return {"ok": True, "units": len(st.units),
            "embedded": len(st.vecs or [])}


_OPS = {"ingest": op_ingest, "search": op_search, "clear": op_clear, "stats": op_stats}


def cmd_memorybench(args):
    """gaius memorybench serve — JSON-lines bridge for supermemoryai/memorybench."""
    if not args or args[0] not in ("serve", "--help", "-h"):
        print("Usage: gaius memorybench serve", file=sys.stderr)
        print("  Reads one JSON request per line on stdin, writes one JSON", file=sys.stderr)
        print("  response per line on stdout. Ops: ingest, search, clear, stats.", file=sys.stderr)
        sys.exit(0 if args and args[0] in ("--help", "-h") else 1)
    if args[0] in ("--help", "-h"):
        print("gaius memorybench serve — JSON-lines bridge for memorybench providers")
        return

    bench = _bench_module()
    # Announce readiness so the TS side can await a handshake instead of sleeping.
    sys.stdout.write(json.dumps({"ok": True, "ready": True,
                                 "protocol": _PROTOCOL_VERSION}) + "\n")
    sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            op = _OPS.get(req.get("op"))
            if op is None:
                resp = {"ok": False, "error": f"unknown op: {req.get('op')!r}"}
            else:
                resp = op(bench, req)
        except Exception as e:  # never let one bad request kill a 500-question run
            resp = {"ok": False, "error": f"{type(e).__name__}: {e}"}
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()
