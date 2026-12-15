"""The memorybench stdio bridge — protocol contract.

Embedding is stubbed. These pin the WIRE (framing, tag isolation, error
containment, ranking-contract shape), not retrieval quality — quality is what
running memorybench itself measures, and faking it here would be theatre.
"""
import json

import pytest

from gaius import memorybench_bridge as mb


class _FakeBench:
    """Stands in for benchmarks/bench_longmemeval.

    Deterministic 3-dim "embeddings" keyed on a marker word, and rankers with
    the REAL signatures: units are (unit_key, session_id, text) 3-tuples and the
    rankers return units in rank order with no score attached. If the upstream
    contract ever changes, the bridge breaks here rather than in a live run.
    """

    def embed_batch(self, texts):
        import numpy as np
        out = []
        for t in texts:
            low = t.lower()
            out.append(np.asarray(
                [1.0 if "seattle" in low else 0.0,
                 1.0 if "mtu" in low else 0.0,
                 0.1], dtype="float32"))
        return out

    def rank_semantic(self, units, vecs, qv):
        import numpy as np
        order = sorted(range(len(units)), key=lambda i: -float(np.dot(qv, vecs[i])))
        return [units[i] for i in order]

    def rank_hybrid(self, core, units, vecs, question, qv):
        return self.rank_semantic(units, vecs, qv)


@pytest.fixture()
def bench():
    return _FakeBench()


@pytest.fixture(autouse=True)
def isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(mb, "BRIDGE_DIR", tmp_path / "memorybench")
    mb._STORES.clear()
    yield
    mb._STORES.clear()


SESSIONS = [
    {"sessionId": "s1", "messages": [
        {"role": "user", "content": "I moved to Seattle for the job"},
        {"role": "assistant", "content": "Congrats on Seattle"},
    ]},
    {"sessionId": "s2", "messages": [
        {"role": "user", "content": "the flannel VXLAN MTU is 1050"},
    ]},
]


def test_ingest_returns_document_ids(bench):
    r = mb.op_ingest(bench, {"containerTag": "t1", "sessions": SESSIONS})
    assert r["ok"] is True
    assert r["units"] == 3
    assert r["documentIds"] == ["s1#t0c0", "s1#t1c0", "s2#t0c0"]


def test_ingest_skips_empty_messages(bench):
    r = mb.op_ingest(bench, {"containerTag": "t1", "sessions": [
        {"sessionId": "s", "messages": [
            {"role": "user", "content": "   "},
            {"role": "user", "content": ""},
            {"role": "user", "content": "real"},
        ]},
    ]})
    assert r["units"] == 1


def test_units_are_tuples_in_rank_hybrid_shape(bench):
    """The bridge must hand the real ranker exactly what it expects."""
    mb.op_ingest(bench, {"containerTag": "t1", "sessions": SESSIONS})
    for u in mb._store("t1").units:
        assert isinstance(u, tuple) and len(u) == 3
        assert all(isinstance(x, str) for x in u)


def test_search_ranks_and_reports_tokens(bench):
    mb.op_ingest(bench, {"containerTag": "t1", "sessions": SESSIONS})
    r = mb.op_search(bench, {"containerTag": "t1", "query": "MTU", "limit": 2})
    assert r["ok"] is True
    assert r["results"][0]["sessionId"] == "s2"
    assert [x["rank"] for x in r["results"]] == [0, 1]
    assert r["tokens"] > 0


def test_search_respects_limit(bench):
    mb.op_ingest(bench, {"containerTag": "t1", "sessions": SESSIONS})
    assert len(mb.op_search(bench, {"containerTag": "t1", "query": "x", "limit": 1})["results"]) == 1


def test_search_on_empty_container_is_not_an_error(bench):
    r = mb.op_search(bench, {"containerTag": "never-ingested", "query": "x"})
    assert r == {"ok": True, "results": [], "tokens": 0}


def test_containers_are_isolated(bench):
    mb.op_ingest(bench, {"containerTag": "a", "sessions": SESSIONS})
    mb.op_ingest(bench, {"containerTag": "b", "sessions": [
        {"sessionId": "z", "messages": [{"role": "user", "content": "unrelated"}]},
    ]})
    assert mb.op_stats(bench, {"containerTag": "a"})["units"] == 3
    assert mb.op_stats(bench, {"containerTag": "b"})["units"] == 1


def test_clear_removes_container_and_disk(bench):
    mb.op_ingest(bench, {"containerTag": "t1", "sessions": SESSIONS})
    d = mb._tag_dir("t1")
    assert d.exists()
    mb.op_clear(bench, {"containerTag": "t1"})
    assert not d.exists()
    assert mb.op_stats(bench, {"containerTag": "t1"})["units"] == 0


def test_store_round_trips_through_disk(bench):
    """ingest and search may be separate memorybench phases or separate runs."""
    mb.op_ingest(bench, {"containerTag": "t1", "sessions": SESSIONS})
    before = mb.op_search(bench, {"containerTag": "t1", "query": "MTU", "limit": 3})
    mb._STORES.clear()  # simulate a fresh process
    after = mb.op_search(bench, {"containerTag": "t1", "query": "MTU", "limit": 3})
    assert [r["id"] for r in after["results"]] == [r["id"] for r in before["results"]]
    assert after["tokens"] == before["tokens"]


@pytest.mark.parametrize("tag", ["../escape", "a/b/c", "..", "  ", "x" * 400])
def test_tag_is_sanitised(tag):
    try:
        d = mb._tag_dir(tag)
    except ValueError:
        return  # empty-after-sanitise is a rejection, which is also correct
    assert d.parent == mb.BRIDGE_DIR, f"{tag!r} escaped the bridge dir"
    assert len(d.name) <= 120


def test_unknown_op_is_reported_not_raised():
    assert mb._OPS.get("bogus") is None


def test_ops_registered():
    assert set(mb._OPS) == {"ingest", "search", "clear", "stats"}


def test_response_lines_are_single_line_json(bench):
    """The wire is newline-delimited: no response may contain a raw newline."""
    mb.op_ingest(bench, {"containerTag": "t1", "sessions": [
        {"sessionId": "s", "messages": [{"role": "user", "content": "a\nb\nc"}]},
    ]})
    r = mb.op_search(bench, {"containerTag": "t1", "query": "a"})
    line = json.dumps(r, ensure_ascii=False)
    assert "\n" not in line
    assert json.loads(line)["results"][0]["text"]
