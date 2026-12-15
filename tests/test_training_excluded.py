"""training_excluded writer — one-directional, gated via enforce_training_excluded.

Sets training_excluded=1 from existing supersession signals. Under test:
  - a row with conflict_with set is excluded
  - a row with tombstoned_at set is excluded
  - a row with review_state=rejected is excluded
  - a row with confidence_source=contradiction is excluded
  - a clean row is left at 0
  - a second run flags zero additional rows
"""
import sqlite3

from gaius._core import enforce_training_excluded


def _db(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "facts.db"))
    conn.execute(
        "CREATE TABLE facts (id INTEGER PRIMARY KEY, fact_key TEXT, domain TEXT, fact_text TEXT, "
        "review_state TEXT, confirmation_count INTEGER, score REAL, outcome TEXT, "
        "confidence_source TEXT, tombstoned_at TEXT, conflict_with TEXT, "
        "training_excluded INTEGER DEFAULT 0)")
    return conn


def _insert(conn, fact_key, fact_text, review_state="auto", confidence_source="agent",
            tombstoned_at=None, conflict_with=None, training_excluded=0):
    conn.execute(
        "INSERT INTO facts (fact_key, domain, fact_text, review_state, confirmation_count, score, "
        "outcome, confidence_source, tombstoned_at, conflict_with, training_excluded) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (fact_key, "ops", fact_text, review_state, 1, 0.5, None, confidence_source,
         tombstoned_at, conflict_with, training_excluded),
    )


def test_conflict_with_excludes_only_flagged_row(tmp_path):
    conn = _db(tmp_path)
    conn.execute(
        "INSERT INTO facts (fact_key, domain, fact_text, review_state, confirmation_count, score, "
        "outcome, confidence_source, tombstoned_at, conflict_with, training_excluded) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("k1", "ops", "conflicted", "auto", 1, 0.5, None, "agent", None, "99", 0),
    )
    conn.execute(
        "INSERT INTO facts (fact_key, domain, fact_text, review_state, confirmation_count, score, "
        "outcome, confidence_source, tombstoned_at, conflict_with, training_excluded) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        ("k2", "ops", "clean", "auto", 1, 0.5, None, "agent", None, None, 0),
    )
    conn.commit()
    enforce_training_excluded(conn)
    rows = dict(conn.execute("SELECT fact_key, training_excluded FROM facts").fetchall())
    assert rows["k1"] == 1
    assert rows["k2"] == 0


def test_tombstoned_at_excludes_only_flagged_row(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, "k1", "tombstoned", tombstoned_at="2026-01-01T00:00:00Z")
    _insert(conn, "k2", "clean")
    conn.commit()
    enforce_training_excluded(conn)
    rows = dict(conn.execute("SELECT fact_key, training_excluded FROM facts").fetchall())
    assert rows["k1"] == 1
    assert rows["k2"] == 0


def test_rejected_review_excludes_only_flagged_row(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, "k1", "rejected", review_state="rejected")
    _insert(conn, "k2", "clean")
    conn.commit()
    enforce_training_excluded(conn)
    rows = dict(conn.execute("SELECT fact_key, training_excluded FROM facts").fetchall())
    assert rows["k1"] == 1
    assert rows["k2"] == 0


def test_contradiction_excludes_only_flagged_row(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, "k1", "contradicted", confidence_source="contradiction")
    _insert(conn, "k2", "clean")
    conn.commit()
    enforce_training_excluded(conn)
    rows = dict(conn.execute("SELECT fact_key, training_excluded FROM facts").fetchall())
    assert rows["k1"] == 1
    assert rows["k2"] == 0


def test_enforce_training_excluded_is_idempotent(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, "k1", "contradicted", confidence_source="contradiction")
    _insert(conn, "k2", "clean")
    conn.commit()
    first = enforce_training_excluded(conn)
    assert first["training_excluded"] == 1
    second = enforce_training_excluded(conn)
    assert second["training_excluded"] == 0
    rows = dict(conn.execute("SELECT fact_key, training_excluded FROM facts").fetchall())
    assert rows["k1"] == 1
    assert rows["k2"] == 0
