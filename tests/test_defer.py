"""cmd_defer writes reopen_at and must not clobber conflict_with.

conflict_with is a fact-ID FK (contradiction linking). The reopen ISO date
belongs in facts.reopen_at; stuffing it into conflict_with destroyed the link.
"""
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ["GAIUS_CONFIG"] = "/dev/null"
_REPO = Path(__file__).parent.parent
sys.path.insert(0, str(_REPO))

import gaius._core as _gaius_mod
from gaius._core import init_db, cmd_defer, _cmd_next_pending_fact


def _insert_pair(conn):
    conn.execute(
        "INSERT INTO facts (fact_key, domain, fact_text, review_state, confidence, "
        "confidence_source, confirmation_count, fact_type, first_seen, last_seen) "
        "VALUES ('target', 'ops', 'the original claim', 'auto', 0.8, 'inferred', 3, "
        "'structural', datetime('now'), datetime('now'))"
    )
    conn.execute(
        "INSERT INTO facts (fact_key, domain, fact_text, review_state, confidence, "
        "confidence_source, confirmation_count, fact_type, first_seen, last_seen, "
        "conflict_with, score) "
        "VALUES ('challenger', 'ops', 'the contradicting claim', 'pending', 0.30, "
        "'contradiction', 1, 'structural', datetime('now'), datetime('now'), "
        "(SELECT id FROM facts WHERE fact_key='target'), 1.0)"
    )
    conn.commit()
    other = conn.execute("SELECT id FROM facts WHERE fact_key='target'").fetchone()[0]
    fid = conn.execute("SELECT id FROM facts WHERE fact_key='challenger'").fetchone()[0]
    return fid, other


def test_defer_preserves_conflict_with_and_reopen_at_requeues(tmp_path, monkeypatch, capsys):
    db = tmp_path / "facts.db"
    monkeypatch.setattr(_gaius_mod, "DB_PATH", db)
    conn = init_db(db)
    fid, other = _insert_pair(conn)
    conn.close()

    cmd_defer([str(fid)])

    conn = sqlite3.connect(str(db))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT review_state, conflict_with, reopen_at FROM facts WHERE id=?",
        (fid,),
    ).fetchone()
    assert row["review_state"] == "deferred"
    assert row["conflict_with"] == str(other)
    assert row["reopen_at"]
    now_iso = datetime.now(timezone.utc).isoformat()
    assert row["reopen_at"] > now_iso

    # Future reopen_at must not re-queue; the FK stays put.
    assert _cmd_next_pending_fact(conn) is False
    still = conn.execute(
        "SELECT review_state, conflict_with FROM facts WHERE id=?", (fid,)
    ).fetchone()
    assert still["review_state"] == "deferred"
    assert still["conflict_with"] == str(other)
    capsys.readouterr()

    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    conn.execute("UPDATE facts SET reopen_at=? WHERE id=?", (past, fid))
    conn.commit()
    assert _cmd_next_pending_fact(conn) is True
    queued = conn.execute(
        "SELECT review_state, conflict_with, reopen_at FROM facts WHERE id=?",
        (fid,),
    ).fetchone()
    assert queued["review_state"] == "pending"
    assert queued["conflict_with"] == str(other)
    assert queued["reopen_at"] == past
    out = capsys.readouterr().out
    assert f"Conflicts with: [{other}]" in out
    conn.close()


def test_init_db_backfills_deferred_iso_dates_out_of_conflict_with(tmp_path, monkeypatch):
    db = tmp_path / "facts.db"
    monkeypatch.setattr(_gaius_mod, "DB_PATH", db)
    conn = init_db(db)
    old_date = "2020-01-01T00:00:00+00:00"
    conn.execute(
        "INSERT INTO facts (fact_key, domain, fact_text, review_state, confidence, "
        "confidence_source, confirmation_count, fact_type, first_seen, last_seen, "
        "conflict_with) "
        "VALUES ('old-defer', 'ops', 'deferred under the overloaded column', "
        "'deferred', 0.30, 'inferred', 1, 'structural', datetime('now'), "
        "datetime('now'), ?)",
        (old_date,),
    )
    conn.execute(
        "INSERT INTO facts (fact_key, domain, fact_text, review_state, confidence, "
        "confidence_source, confirmation_count, fact_type, first_seen, last_seen, "
        "conflict_with, reopen_at) "
        "VALUES ('live-fk', 'ops', 'deferred after the split, real contradiction', "
        "'deferred', 0.30, 'contradiction', 1, 'structural', datetime('now'), "
        "datetime('now'), '99', '2026-09-01T00:00:00+00:00')"
    )
    conn.execute(
        "INSERT INTO facts (fact_key, domain, fact_text, review_state, confidence, "
        "confidence_source, confirmation_count, fact_type, first_seen, last_seen, "
        "conflict_with) "
        "VALUES ('pending-fk', 'ops', 'pending with a real contradiction', "
        "'pending', 0.30, 'contradiction', 1, 'structural', datetime('now'), "
        "datetime('now'), '7')"
    )
    conn.commit()
    conn.close()

    conn = init_db(db)
    old = conn.execute(
        "SELECT review_state, conflict_with, reopen_at FROM facts WHERE fact_key='old-defer'"
    ).fetchone()
    live = conn.execute(
        "SELECT review_state, conflict_with, reopen_at FROM facts WHERE fact_key='live-fk'"
    ).fetchone()
    pending = conn.execute(
        "SELECT review_state, conflict_with, reopen_at FROM facts WHERE fact_key='pending-fk'"
    ).fetchone()
    conn.close()

    assert old["review_state"] == "deferred"
    assert old["conflict_with"] is None
    assert old["reopen_at"] == old_date

    assert live["review_state"] == "deferred"
    assert live["conflict_with"] == "99"
    assert live["reopen_at"] == "2026-09-01T00:00:00+00:00"

    assert pending["review_state"] == "pending"
    assert pending["conflict_with"] == "7"
    assert pending["reopen_at"] is None
