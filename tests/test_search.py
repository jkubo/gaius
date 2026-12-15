"""Exercise the public read path from database rows to user-visible evidence."""
import os
import sqlite3
from datetime import datetime, timezone

import pytest

os.environ["GAIUS_CONFIG"] = "/dev/null"

from gaius import _core, search


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    path = tmp_path / "facts.db"
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript("""
        CREATE TABLE facts (id INTEGER PRIMARY KEY, domain, fact_key, fact_text, first_seen,
                            last_seen, tombstoned_at, outcome, review_state, conflict_with, sessions);
        INSERT INTO facts VALUES
          (1,'ops','s1','schedule export from archive','2025-01-01','2026-01-01',NULL,NULL,'auto',NULL,NULL),
          (2,'ops','s2','schedule report','2026-01-01','2026-01-01',NULL,NULL,'pending','3','["a","a","b"]'),
          (3,'ops','s3','schedule daily','2026-01-01','2026-01-01',NULL,NULL,'auto',NULL,'["b"]'),
          (4,'ops','s4','related note','2026-01-01','2026-01-01',NULL,NULL,'auto',NULL,NULL),
          (5,'ops','s5','schedule untrusted',NULL,NULL,NULL,NULL,'rejected',NULL,NULL),
          (6,'ops','s6','schedule tombstone',NULL,NULL,'today',NULL,'auto',NULL,NULL),
          (7,'ops','s7','schedule rejected',NULL,NULL,NULL,'rejected','auto',NULL,NULL),
          (8,'dev','s8','schedule other domain',NULL,NULL,NULL,NULL,'auto',NULL,NULL);
    """)
    conn.execute("INSERT INTO facts(id,domain,fact_key,fact_text) VALUES(9,'ops','s9',?)",
                 ("schedule confidential " + "a " * 300 + "xai-" + "A" * 24,))
    conn.commit()
    monkeypatch.setattr(_core, "DB_PATH", path)
    monkeypatch.setattr(search, "_graph_candidates", lambda *_: {4: 10, 5: 9, 6: 7, 9: 6})
    yield conn
    conn.close()


def test_budget_and_trust_before_truncation(corpus):
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    lookup = lambda n: search.search_facts(corpus, "schedule", "ops", n, now=now)
    assert [hit["fact"]["id"] for hit in lookup(2)] == [3, 2]
    hits = lookup(10)
    assert [hit["fact"]["id"] for hit in hits] == [3, 2, 1, 4]
    text = search.render_results(hits, now)
    assert "conflict" in text and "sessions=2" in text and "graph relevance" in text
    assert "confidential" not in text and "untrusted historical" in text


def test_floor_applies_to_graph_and_measured_zero(corpus, monkeypatch):
    monkeypatch.setattr(search, "_similarities", lambda *_: {1: 0, 2: 0.21, 3: -0.1, 4: 0.2})
    assert search.search_facts(corpus, "schedule", "ops") == []


def test_unavailable_index_and_older_schema(corpus):
    corpus.execute("ALTER TABLE facts DROP COLUMN review_state")
    assert search.search_facts(corpus, "schedule", limit=1, embed=lambda s: [0.1], now=datetime(2026, 1, 1, tzinfo=timezone.utc))[0]["fact"]["id"] == 3
    assert search.search_facts(corpus, "????") == []
    corpus.execute("ALTER TABLE facts DROP COLUMN outcome")
    corpus.execute("ALTER TABLE facts DROP COLUMN tombstoned_at")
    assert search.search_facts(corpus, "daily", graph=False, embed=lambda s: 42)


@pytest.mark.parametrize("bad", [0, -1, True, 51])
def test_limit_guard(corpus, bad):
    with pytest.raises(ValueError):
        search.search_facts(corpus, "topic", limit=bad)


def test_cli_readonly(corpus, monkeypatch, capsys):
    import sys
    before = _core.DB_PATH.read_bytes()
    monkeypatch.setattr(sys, "argv", ["gaius", "search", "schedule", "--domain", "ops",
                                      "--no-semantic", "--limit", "2"])
    _core.main()
    response = capsys.readouterr().out
    assert response.count("**[") == 2
    assert "schedule daily" in response
    assert _core.DB_PATH.read_bytes() == before


def test_mcp_redaction_and_total_limit(corpus, monkeypatch):
    pytest.importorskip("mcp")
    from gaius import mcp_server, telemetry
    calls = []
    monkeypatch.setattr(mcp_server, "DB_PATH", _core.DB_PATH)
    monkeypatch.setattr(mcp_server, "_embed", lambda _: None)
    monkeypatch.setattr(telemetry, "log_tool_event", lambda **row: calls.append(row))
    assert mcp_server.gaius_search("schedule", "ops", 2).count("**[") == 2
    assert calls[0]["tool_input"] == {"redacted": True}
    assert "filter" in mcp_server.gaius_search("xai-" + "A" * 24)


def _ids(rows):
    return [r["fact"]["id"] for r in rows]


def _corpus_with_rows(conn, bodies):
    conn.execute("DELETE FROM facts")
    conn.executemany(
        "INSERT INTO facts(id, domain, fact_key, fact_text, first_seen, review_state)"
        " VALUES(?, 'reviewtest', ?, ?, '2026-01-01', 'auto')",
        [(i, f"private-key-name-{i}", text) for i, text in enumerate(bodies, 1)])
    conn.commit()


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


def test_bm25_tokenizes_identifiers_and_rewards_rare_terms(corpus):
    import math
    _corpus_with_rows(corpus, [
        "apply queue queue queue queue", "apply queue for shard-9", "apply queue",
        "apply queued", "queue retention", "dequeue item", "retain queue",
    ])
    # The default remains substring matching, including partial words.
    assert _ids(search.search_facts(corpus, "queue", graph=False, now=NOW)) == list(range(1, 8))
    trace = {}
    hits = search.search_facts(corpus, "queue shard queue", graph=False, ranking="bm25",
                               now=NOW, audit=trace)
    assert _ids(hits)[:2] == [2, 1]
    assert set(_ids(hits)) == {1, 2, 3, 5, 7}
    assert trace["term_count"] == 2
    assert trace["bm25"]["documents"] == 7
    best = trace["results"][0]
    assert best["document_length"] == 5
    common, rare = best["terms"]
    assert (common["position"], common["df"], common["tf"]) == (1, 5, 1)
    assert (rare["position"], rare["df"], rare["tf"]) == (2, 1, 1)
    assert rare["idf"] == pytest.approx(math.log(1 + (7 - 1 + .5) / (1 + .5)))
    assert common["contribution"] < rare["contribution"]
    assert best["bm25"] == pytest.approx(sum(t["contribution"] for t in best["terms"]))
    assert best["lexical"] == 1 and best["score"] == pytest.approx(.4)
    assert trace["results"][1]["terms"][0]["tf"] == 4


@pytest.mark.parametrize("ranking", ["legacy", "bm25", "rrf"])
def test_evidence_reranks_before_limit_in_all_modes(corpus, ranking):
    trace = {}
    hits = search.search_facts(corpus, "schedule", "ops", 4, ranking=ranking,
                               preferred_domains=("ops",), audit=trace, now=NOW)
    assert _ids(hits) == [3, 2, 1, 4]
    assert _ids(search.search_facts(corpus, "schedule", "ops", 1,
                                   ranking=ranking, now=NOW)) == [3]
    assert trace["counts"]["active_in_scope"] == 5
    assert trace["counts"]["filtered"] == 1
    assert trace["counts"]["graph_filled"] == 1
    if ranking != "legacy":
        assert trace["bm25"]["documents"] == 4
        assert trace["results"][0]["terms"][0]["df"] == 3
    first, second, old, graph = trace["results"]
    assert first["factors"] == {"review": 1.0, "freshness": 1.0, "preference": 1.5}
    assert second["factors"]["review"] == .6
    assert second["evidence"]["conflict"] and second["evidence"]["sessions"] == 2
    assert old["factors"]["freshness"] < .1
    assert graph["match"] == "graph" and graph["graph_relevance"] == 10
    assert graph["score"] == 15
    assert "terms" not in graph and "fusion_score" not in graph


@pytest.mark.parametrize("ranking", ["bm25", "rrf"])
def test_fusion_uses_eligible_lists_and_shared_ranks(corpus, monkeypatch, ranking):
    _corpus_with_rows(corpus, ["quartz sample", "quartz quartz", "quartz sample",
                               "unrelated token", "quartz sample", "quartz"])
    corpus.execute("UPDATE facts SET review_state='rejected' WHERE id=6")
    monkeypatch.setattr(search, "_similarities",
                        lambda *_: {1: .5, 2: .3, 3: .5, 4: .8, 5: .29, 6: .99})
    trace = {}
    rows = search.search_facts(corpus, "quartz", graph=False, ranking=ranking,
                               audit=trace, now=NOW)
    assert set(_ids(rows)) == {1, 2, 3, 4}
    assert trace["counts"]["below_floor"] == 1
    hit = {x["id"]: x for x in trace["results"]}
    assert hit[4]["match"] == "semantic" and hit[4]["terms"] == []
    assert hit[1]["match"] == "hybrid"
    assert hit[1]["score"] == hit[3]["score"]
    assert _ids(rows).index(1) < _ids(rows).index(3)
    if ranking == "rrf":
        assert (hit[1]["lexical_rank"], hit[1]["semantic_rank"]) == (2, 2)
        assert hit[1]["score"] == pytest.approx(2 / 62)
        assert hit[2]["score"] == pytest.approx(1 / 61 + 1 / 64)
        assert hit[4]["lexical_rank"] is None
        assert hit[4]["score"] == pytest.approx(1 / 61)
    else:
        assert hit[2]["score"] == pytest.approx(.4 + .6 * .3)
        assert hit[4]["score"] == pytest.approx(.6 * .8)


@pytest.mark.parametrize("ranking", ["legacy", "bm25", "rrf"])
def test_diversity_deduplicates_after_scoring_and_retains_dissent(corpus, ranking):
    _corpus_with_rows(corpus, [
        "quartz queue enabled", "quartz queue disabled", "quartz  queue enabled",
        "quartz report retention",
    ])
    corpus.execute("UPDATE facts SET review_state='pending' WHERE id=1")
    trace = {}
    rows = search.search_facts(corpus, "quartz", graph=False, now=NOW, ranking=ranking,
                               diverse=True, audit=trace)
    assert _ids(rows) == [2, 4, 3]
    assert trace["counts"]["duplicate"] == 1
    assert trace["results"][0]["diversity_factor"] == 1
    assert trace["results"][-1]["diversity_factor"] == pytest.approx(1 / 1.5)
    assert _ids(search.search_facts(corpus, "quartz", graph=False, now=NOW, ranking=ranking,
                                   diverse=True, limit=2)) == [2, 4]


def test_graph_fill_after_duplicates_and_never_above_budget(corpus, monkeypatch):
    _corpus_with_rows(corpus, ["glacier margin", "glacier margin", "separate issue"])
    monkeypatch.setattr(search, "_graph_candidates", lambda *_: {3: 1000})
    for limit in (1, 2):
        rows = search.search_facts(corpus, "glacier", ranking="bm25", diverse=True, now=NOW,
                                   limit=limit)
        assert _ids(rows) == [1, 3][:limit]


def test_abstentions_have_stable_reasons_without_filtered_content(corpus, monkeypatch):
    trace = {}
    for query, domain, reason in [
        ("?!", "", "no_search_terms"),
        ("topic", "absent", "no_active_rows"),
        ("missing", "ops", "no_eligible_match"),
    ]:
        rows = search.search_facts(corpus, query, domain, ranking="rrf", graph=False, audit=trace)
        assert rows == [] and trace["results"] == []
        assert trace["abstention"] == reason
    monkeypatch.setattr(search, "_similarities", lambda *_: {1: .1, 2: 0, 3: -.1, 4: .2})
    assert not search.search_facts(corpus, "schedule", "ops", ranking="rrf", audit=trace)
    assert trace["abstention"] == "no_match_above_floor"
    assert trace["counts"]["below_floor"] == 4


def test_explanations_omit_freeform_metadata_queries_and_private_values(corpus, monkeypatch, capsys):
    import json
    _corpus_with_rows(corpus, ["waterfall privateexcerpt"])
    corpus.execute("UPDATE facts SET review_state='privateverdict', sessions=?",
                   (json.dumps(["privatesession"]),))
    corpus.commit()
    query = "waterfall hiddenquestion"
    search.cmd_search([query, "--domain", "reviewtest", "--ranking", "rrf", "--diverse",
                       "--explain", "--no-semantic"])
    response = capsys.readouterr().out
    audit = json.loads(response)
    assert audit["schema"] == "gaius.search.explain.v1"
    assert audit["ranking"] == "rrf" and audit["diverse"]
    assert audit["vector"] == "disabled"
    assert audit["results"][0]["evidence"]["sessions"] == 1
    assert audit["results"][0]["evidence"]["review"] == "unknown"
    for word in ("waterfall", "hiddenquestion", "private", "reviewtest"):
        assert word not in response
    assert "privateexcerpt" in search.search_text(corpus, query, ranking="bm25")


def test_explain_cli_mcp_parity_and_telemetry(corpus, monkeypatch, capsys):
    import json
    pytest.importorskip("mcp")
    from gaius import mcp_server, telemetry
    _corpus_with_rows(corpus, ["sample report"])
    corpus.execute("UPDATE facts SET first_seen=NULL")
    corpus.commit()
    calls = []
    monkeypatch.setattr(mcp_server, "DB_PATH", _core.DB_PATH)
    monkeypatch.setattr(mcp_server, "_embed", lambda _: pytest.fail("offline mode called embed"))
    monkeypatch.setattr(telemetry, "log_tool_event", lambda **row: calls.append(row))
    search.cmd_search(["sample", "--domain", "reviewtest", "--ranking", "bm25",
                       "--diverse", "--explain", "--no-semantic"])
    cli = json.loads(capsys.readouterr().out)
    result = mcp_server.gaius_search("sample", "reviewtest", ranking="bm25", diverse=True,
                                     explain=True, semantic=False)
    assert cli == json.loads(result)
    assert "sample" not in result and "reviewtest" not in result
    assert calls[0]["tool_input"] == {"redacted": True}
    assert "private" not in mcp_server.gaius_search("sample", ranking="private", explain=True)


def test_real_vector_index_best_chunk_and_floor(corpus):
    import struct
    vec = pytest.importorskip("sqlite_vec")
    if not hasattr(corpus, "enable_load_extension"):
        pytest.skip("SQLite extension support disabled")
    corpus.enable_load_extension(True)
    try:
        vec.load(corpus)
    finally:
        corpus.enable_load_extension(False)
    corpus.execute("CREATE VIRTUAL TABLE fact_embeddings USING vec0(embedding float[2], fact_id integer)")
    corpus.executemany("INSERT INTO fact_embeddings (fact_id,embedding) VALUES (?,?)", [
        (i, struct.pack("2f", *v)) for i, v in
        [(1, (0, 1)), (2, (1, 0)), (2, (0, 1)), (4, (-1, 0)), (5, (1, 0)), (9, (1, 0))]])
    trace = {}
    rows = search.search_facts(corpus, "schedule", "ops", now=NOW, ranking="rrf",
                               embed=lambda _: [1.0, 0.0], audit=trace)
    assert _ids(rows) == [2, 3]
    assert trace["vector"] == "available"
    assert trace["counts"]["below_floor"] == 2
    assert trace["results"][0]["cosine"] == 1
    assert trace["results"][1]["cosine"] is None


@pytest.mark.parametrize("value,status", [
    (None, "embedding_unavailable"), ([0, 0], "invalid_embedding"),
    ([float("nan")], "invalid_embedding"), ([float("inf")], "invalid_embedding"),
    ([1, 1], "invalid_embedding"), ("malformed", "invalid_embedding"),
    ([1, 0], "index_unavailable"),
])
def test_invalid_semantic_inputs_fall_back_to_lexical(corpus, value, status):
    corpus.execute("CREATE TABLE fact_embeddings (fact_id INTEGER, embedding BLOB)")
    corpus.execute("INSERT INTO fact_embeddings VALUES (1, NULL)")
    trace = {}
    hits = search.search_facts(corpus, "schedule", "ops", ranking="bm25", now=NOW,
                               graph=False, embed=lambda _: value, audit=trace)
    assert _ids(hits) == [3, 2, 1]
    assert trace["vector"] == status


def test_no_vector_index_skips_the_embedder(corpus):
    trace = {}
    rows = search.search_facts(corpus, "schedule", ranking="rrf", graph=False, audit=trace,
                               embed=lambda _: pytest.fail("embedded without index"))
    assert rows and trace["vector"] == "index_unavailable"
    corpus.execute("CREATE TABLE fact_embeddings (fact_id INTEGER, embedding BLOB)")
    rows = search.search_facts(corpus, "schedule", ranking="rrf", graph=False, audit=trace,
                               embed=lambda _: pytest.fail("embedded with empty index"))
    assert rows and trace["vector"] == "no_neighbors"


def test_query_rejection_precedes_any_adapter_call(corpus, monkeypatch):
    monkeypatch.setattr(search, "_similarities", lambda *_: pytest.fail("embedded before validation"))
    monkeypatch.setattr(search, "_graph_candidates", lambda *_: pytest.fail("graph before validation"))
    with pytest.raises(ValueError, match="filter"):
        search.search_facts(corpus, "xai-" + "X" * 24, ranking="rrf", audit={})
    with pytest.raises(ValueError, match="ranking"):
        search.search_facts(corpus, "hello", ranking="unsafe")
