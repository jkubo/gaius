"""Corpus snapshot correctness with synthetic WAL writers and embeddings."""

import math
import sqlite3
import struct
import sys
from contextlib import closing

import pytest

from gaius import _core, facts, landscape, scoring, snapshot


def _vector(*values):
    return [*values] + [0.0] * (landscape._EMBED_DIM - len(values))


def _blob(*values):
    return struct.pack(f"{landscape._EMBED_DIM}f", *_vector(*values))


@pytest.fixture
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(facts, "HAS_SQLITE_VEC", False)
    monkeypatch.setattr(landscape, "HAS_SQLITE_VEC", True)
    with closing(facts.init_db()) as conn:
        # Exercise every chunk even without sqlite-vec installed.
        conn.execute("CREATE TABLE fact_embeddings (fact_id INTEGER, embedding BLOB)")
        conn.executemany(
            "INSERT INTO facts (id, domain, fact_key, fact_text) VALUES (?, 'ops', ?, ?)",
            [(1, "one", "Fixed fixed widget cache"),
             (2, "two", "NEVER restart a widget, without checking the cache."),
             (3, "three", "widget キャッシュ cache")])
        conn.executemany("INSERT INTO fact_embeddings VALUES (?, ?)",
                         [(1, _blob(0.7)), (2, _blob(0.1))])
        conn.commit()
        yield conn


@pytest.fixture
def cache(db):
    with closing(snapshot.CorpusCache()) as cache:
        yield cache


def test_immutable_and_same_document_statistics(db, cache):
    snap = cache.warm()
    assert cache.get() is snap and cache.valid(snap)
    assert (cache.hits, cache.misses) == (1, 1)
    terms = ["fixed", "widget", "cache", "widget", "キャッシュ", "unknown"]
    entries = landscape._corpus_entries(db, None, None)
    df, avg_len = scoring._build_bm25_doc_freq(entries, scoring.DECISION_KEYWORDS.union(terms))
    assert snap.avg_len == avg_len
    assert len(snap.entries) == len(entries)
    for row, stored in zip(entries, snap.entries):
        n = len(entries)
        assert scoring.compute_entry_tfidf_score(row, df, n) == snap.tfidf[row["fact_id"]]
        assert scoring.bm25_score(terms, row, df, n, avg_len) == (
            scoring.bm25_score(terms, stored, snap.doc_freq, n, snap.avg_len))
    with pytest.raises(TypeError):
        snap.entries[0]["graph_expanded"] = True
    with pytest.raises(TypeError):
        snap.entries[0]["sections"]["key_concepts"] = "poison"
    with pytest.raises(TypeError):
        snap.entries[0]["fact"]["fact_text"] = "poison"
    with pytest.raises(TypeError):
        snap.doc_freq["widget"] = 0
    with pytest.raises(TypeError):
        snap.tfidf[1] = 1
    assert "widget" not in repr(snap)


@pytest.mark.parametrize("numpy", [False, True])
def test_multichunk_semantic_floor_and_zero_match_direct_path(db, cache, monkeypatch, numpy):
    if numpy:
        pytest.importorskip("numpy")
    else:
        monkeypatch.setitem(sys.modules, "numpy", None)
    monkeypatch.setattr(snapshot, "_BATCH", 2)
    db.executemany("INSERT INTO fact_embeddings VALUES (?, ?)", [
        (1, _blob(0.8, 0.1)), (1, _blob(-0.1)), (2, _blob(0.0, 1.0)),
        (3, b"broken"), (3, _blob(float("nan"))),
    ])
    db.commit()
    snap = cache.get()
    for q in [_vector(1.0), _vector(0.0, 1.0), _vector(0.0, 0.3),
              _vector(0.0, math.nextafter(0.3, 0.0)), _vector(0.0, math.nextafter(0.3, 1.0))]:
        expected = landscape._fact_similarities(db, q)
        actual = snap.similarities(q)
        assert actual.keys() == expected.keys() == {"one", "two"}
        for key, value in expected.items():
            assert scoring.below_semantic_floor(value) == scoring.below_semantic_floor(actual[key])
            if value >= 0.3 or value == 0.0:
                assert value == actual[key]
    assert snap.similarities(_vector(0.0)) == {"one": 0.0, "two": 0.0}


def test_read_only_and_recovery_after_close(db, cache):
    first = cache.get()
    with pytest.raises(sqlite3.OperationalError):
        cache._conn.execute("UPDATE facts SET score=1")
    cache.close()
    cache.close()
    assert not cache.valid(first)
    assert cache.get() is not first


def test_invalidate_on_commit_including_vector_and_review_changes(db, cache):
    first = cache.get()
    db.execute("UPDATE facts SET fact_text = 'new prose' WHERE id = 1")
    assert cache.valid(first)  # WAL uncommitted write remains invisible.
    db.commit()
    assert not cache.valid(first)
    second = cache.get()
    assert second.entries[0]["fact"]["fact_text"] == "new prose"
    assert second.doc_freq["prose"] == 1
    db.execute("UPDATE fact_embeddings SET embedding=? WHERE fact_id=1", (_blob(0.9),))
    db.commit()
    third = cache.get()
    assert third is not second and third.similarities(_vector(1.0))["one"] == pytest.approx(0.9)
    db.execute("UPDATE facts SET review_state='rejected' WHERE id=1")
    db.execute("UPDATE facts SET tombstoned_at='2026-12-01' WHERE id=2")
    db.execute("UPDATE facts SET outcome='rejected' WHERE id=3")
    db.commit()
    last = cache.get()
    assert not last.entries and not last.doc_freq and last.avg_len == 1.0
    assert last.similarities(_vector(1.0)) == {}
    assert not cache.valid(first) and cache.valid(last)
    assert (cache.hits, cache.misses) == (0, 4)


def test_writer_during_build_cannot_publish_stale_rows(db, cache, monkeypatch):
    original = landscape._corpus_entries

    def racing_writer(conn, domain, task, **kwargs):
        rows = original(conn, domain, task, **kwargs)
        db.execute("UPDATE facts SET review_state='rejected' WHERE id=1")
        db.commit()
        return rows

    with monkeypatch.context() as patched:
        patched.setattr(landscape, "_corpus_entries", racing_writer)
        with pytest.raises(sqlite3.OperationalError, match="changed"):
            cache.get()
    assert cache._snapshot is None
    assert {row["uuid"] for row in cache.get().entries} == {"two", "three"}


def test_database_replaced_or_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(facts, "HAS_SQLITE_VEC", False)
    live, incoming = tmp_path / "live.db", tmp_path / "incoming.db"
    for path, text in [(live, "old"), (incoming, "replacement")]:
        with closing(facts.init_db(path)) as db:
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("INSERT INTO facts(domain,fact_key,fact_text) VALUES ('ops','k',?)", (text,))
            db.commit()
    with closing(snapshot.CorpusCache(live)) as cache:
        first = cache.get()
        assert not first.similarities(_vector(1.0))
        incoming.replace(live)
        assert not cache.valid(first)
        latest = cache.get()
        assert latest.entries[0]["fact"]["fact_text"] == "replacement"
        live.unlink()
        assert not cache.valid(latest)
        with pytest.raises(sqlite3.OperationalError):
            cache.get()
        assert not live.exists()


def test_credential_filter_applies_on_refresh_and_metadata_never_retained(db, cache, capsys):
    first = cache.get()
    value = "sk-" + "T" * 32
    db.execute("UPDATE facts SET fact_text=? WHERE id=1", ("private " + "x " * 2000 + value,))
    db.commit()
    second = cache.get()
    assert not cache.valid(first)
    assert {row["uuid"] for row in second.entries} == {"two", "three"}
    assert second.screened == 1
    assert "private" not in second.doc_freq and "one" not in second.similarities(_vector(1.0))
    db.execute("UPDATE facts SET provenance=? WHERE id=2", (value,))
    db.commit()
    with pytest.raises(sqlite3.OperationalError) as failure:
        cache.get()
    assert cache._snapshot is None
    assert not cache.valid(second)
    assert value not in str(failure.value)
    printed = capsys.readouterr()
    assert value not in printed.out + printed.err


@pytest.mark.parametrize("semantic", [False, True])
@pytest.mark.parametrize("policy", ["default", "checked"])
def test_direct_and_cache_rankings_match_including_all_signals(db, cache, monkeypatch, semantic, policy):
    from datetime import datetime, timezone
    from unittest.mock import Mock

    # Hold the evidence clock fixed so the raw floating-point scores can be
    # compared as well as their rendered representation.
    now = datetime(2026, 12, 15, tzinfo=timezone.utc)
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr(landscape, "datetime", clock)
    monkeypatch.setattr(landscape, "INJECT_MIN_PRIORITY", 0)
    db.execute("UPDATE facts SET first_seen='2026-10-01',last_seen='2026-12-12', "
               "score=0.8, fact_type='incident', agents=?,sessions=?,"
               "last_verified_at='2026-12-14',last_verification_result='pass' WHERE id=1",
               ('["reader","author"]', '["s1","s2"]'))
    db.commit()
    snap = cache.get()
    opts = dict(task='fixed "widget cache" widget', policy=policy,
                budget=1000, seen=set(), cap=1.2, limit=8)
    q = _vector(1.0)
    direct = landscape._rank_facts(landscape._corpus_entries(db, None, None),
                                   landscape._fact_similarities(db, q) if semantic else {}, **opts)
    warm = landscape._rank_facts(snap.entries, snap.similarities(q) if semantic else {},
                                 snapshot=snap, **opts)
    assert direct[0]
    assert warm == direct


def test_without_sqlite_vec_the_cache_still_supports_keyword_only(db, cache, monkeypatch):
    monkeypatch.setattr(landscape, "HAS_SQLITE_VEC", False)
    monkeypatch.setattr(snapshot, "_vectors", lambda *args: pytest.fail("attempted virtual table read"))
    snap = cache.get()
    assert snap.doc_freq["cache"] == 2
    assert snap.similarities(_vector(1.0)) == {}
