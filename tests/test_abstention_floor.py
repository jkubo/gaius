"""Semantic abstention floor — sub-threshold facts are dropped, not down-weighted.

A query whose every candidate sits below cosine 0.3 must return an empty
result list. The previous `score *= 0.1` / `hybrid = 0.4 * kw * 0.1` penalty
still left those facts occupying a non-empty top-K.
"""
import inspect
import os
from pathlib import Path

os.environ["GAIUS_CONFIG"] = "/dev/null"

from gaius.scoring import (  # noqa: E402
    SEMANTIC_COSINE_FLOOR,
    below_semantic_floor,
    rank_hybrid_with_floor,
)


def test_query_below_threshold_returns_empty():
    """A query with no facts above the similarity threshold returns [].

    Keyword scores are deliberately high: under the old penalty those facts
    would still rank into a padded top-K. Abstention must drop them instead.
    """
    assert SEMANTIC_COSINE_FLOOR == 0.3
    items = [
        {"kw_score": 1.0, "sem_score": 0.05,
         "fact_text": "flannel MTU is 1050 on the overlay"},
        {"kw_score": 0.9, "sem_score": 0.29,
         "fact_text": "nightly etcd snapshot cron on the control plane"},
        {"kw_score": 0.7, "sem_score": 0.10,
         "fact_text": "boilerplate inject note about the cluster"},
    ]
    # inject path: known cosine < floor → exclude (do not append / do not *0.1)
    assert all(below_semantic_floor(it["sem_score"]) for it in items)
    # search path: ranked list is empty, not a *0.1-padded top-K
    results = rank_hybrid_with_floor(items, limit=10)
    assert results == []
    # Mixing in one above-floor fact must return only that fact — the
    # sub-floor items must not pad the list even when a slot is free.
    mixed = items + [{"kw_score": 0.1, "sem_score": 0.9, "fact_text": "on-topic"}]
    kept = rank_hybrid_with_floor(mixed, limit=10)
    assert len(kept) == 1
    assert kept[0]["sem_score"] == 0.9

    # Call sites must use the floor, not the old down-weight.
    from gaius import landscape as L
    inject_src = inspect.getsource(L._rank_facts)
    assert "below_semantic_floor" in inject_src
    assert "score *= 0.1" not in inject_src
    mcp_src = (Path(__file__).resolve().parent.parent / "gaius" / "search.py").read_text()
    assert "rank_hybrid_with_floor" in mcp_src
    assert 'item["kw_score"] * 0.1' not in mcp_src


def test_keyword_only_without_semantic_score_still_ranks():
    """sem_score 0 is 'no semantic signal', not a floor hit — keyword search must still return."""
    items = [{"kw_score": 0.8, "sem_score": 0.0, "fact_text": "flannel MTU is 1050"}]
    got = rank_hybrid_with_floor(items, limit=10)
    assert len(got) == 1
    assert got[0]["hybrid"] == 0.4 * 0.8
    # Boundary: 0.3 is kept; just-below is dropped.
    at_floor = rank_hybrid_with_floor(
        [{"kw_score": 0.0, "sem_score": SEMANTIC_COSINE_FLOOR}], limit=1)
    below = rank_hybrid_with_floor(
        [{"kw_score": 1.0, "sem_score": SEMANTIC_COSINE_FLOOR - 0.001}], limit=1)
    assert len(at_floor) == 1
    assert below == []
