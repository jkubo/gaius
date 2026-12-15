"""Exercise search and diagnostic fallbacks without optional extensions or services."""
from contextlib import closing
from datetime import datetime, timezone
import sqlite3
import sys
from unittest.mock import Mock

import pytest

from gaius import _core, doctor, kg, search


@pytest.fixture
def facts(tmp_path, monkeypatch):
    path = tmp_path / "facts.db"
    monkeypatch.setattr(_core, "DB_PATH", path)
    monkeypatch.setitem(sys.modules, "sqlite_vec", None)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE facts (id INTEGER, domain, fact_text, first_seen, fact_type);
            INSERT INTO facts VALUES
                (1,'ops','queue size',NULL,NULL), (2,'ops','related note',NULL,NULL),
                (3,'ops','other note',NULL,NULL), (4,'ops',' ',NULL,NULL),
                (5,'ops','queue snapshot','1900-01-01','live'), (6,'ops','no relation',NULL,NULL);
        """)
    with closing(search.open_search_db(path)) as db:
        yield db


def test_graph_fill_requires_positive_finite_scores_and_eligible_rows(facts, monkeypatch):
    candidates = [{"fact_id": i, "relevance": score}
                  for i, score in [(2, 2), (3, float("inf")), (6, 0), (4, 3), (5, 4)]]
    monkeypatch.setattr(kg, "entity_expand_facts", Mock(return_value=candidates))
    trace = {}
    rows = search.search_facts(facts, "queue", audit=trace,
                               now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert [(r["fact"]["id"], r["match"]) for r in rows] == [(1, "lexical"), (2, "graph")]
    assert trace["graph"] == "available"
    assert trace["counts"]["malformed"] == trace["counts"]["zero_weight"] == 1
    assert trace["counts"]["graph_filled"] == 1


def test_graph_error_preserves_keyword_search(facts, monkeypatch):
    monkeypatch.setattr(kg, "entity_expand_facts", Mock(side_effect=sqlite3.OperationalError))
    trace = {}
    rows = search.search_facts(facts, "size", audit=trace)
    assert trace["graph"] == "unavailable"
    assert [r["fact"]["id"] for r in rows] == [1]
    assert search.search_text(facts, "absent") == "No matching facts."


def test_vector_scores_ignore_nonfinite_distances_and_keep_best_chunk():
    db = Mock()
    db.execute.side_effect = [Mock(fetchone=lambda: (1,)),
                              [(1, float("nan")), (2, float("inf")), (3, 0.0), (3, 1.0)]]
    trace = {}
    assert search._similarities(db, "queue", lambda _: [1.0], 2, trace) == {3: 1.0}
    assert trace["vector"] == "available"


@pytest.mark.parametrize("options, message", [
    ({"query": "  "}, "query"), ({"query": "x" * 4097}, "query"),
    ({"query": "ok", "domain": "x" * 129}, "domain"),
    ({"query": "ok", "diverse": 1}, "diversity"),
    ({"query": "ok", "explain": "false"}, "explanations"),
])
def test_search_rejects_invalid_options_before_database_access(options, message):
    with pytest.raises(ValueError, match=message):
        search.search_text(None, **options)


def test_search_cli_reports_invalid_input(facts, capsys):
    with pytest.raises(SystemExit) as exc:
        search.cmd_search(["queue", "--limit", "0", "--no-semantic"])
    assert exc.value.code == 2
    assert "result limit" in capsys.readouterr().err


def test_search_cli_does_not_create_missing_corpus(tmp_path, monkeypatch, capsys):
    path = tmp_path / "missing.db"
    monkeypatch.setattr(_core, "DB_PATH", path)
    with pytest.raises(SystemExit) as exc:
        search.cmd_search(["queue", "--no-semantic"])
    assert exc.value.code == 2
    assert "Cannot read the facts database" in capsys.readouterr().err
    assert not path.exists()


@pytest.mark.parametrize("hours", ["0", "8761"])
def test_doctor_rejects_invalid_window(hours, capsys):
    with pytest.raises(SystemExit) as exc:
        doctor.cmd_doctor(["--hours", hours])
    assert exc.value.code == 2
    assert "--hours must be between 1 and 8760" in capsys.readouterr().err


def test_doctor_without_installation_or_databases(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(doctor, "version", Mock(side_effect=doctor.PackageNotFoundError))
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setenv("GAIUS_TELEMETRY_DB", str(tmp_path / "telemetry.db"))
    doctor.cmd_doctor([])
    out = capsys.readouterr().out
    assert "installed unknown" in out and "Version mismatch" not in out
    assert "facts unavailable" in out and "No delivery observations" in out
    assert not list(tmp_path.iterdir())


def test_doctor_distinguishes_retrieval_from_delivery(tmp_path, monkeypatch, capsys):
    path = tmp_path / "telemetry.db"
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setenv("GAIUS_TELEMETRY_DB", str(path))
    monkeypatch.setattr(doctor, "version", lambda _: "0.0.0+stale")
    monkeypatch.setattr(doctor, "time", Mock(time=lambda: 10000))
    with closing(sqlite3.connect(_core.DB_PATH)) as db:
        db.executescript("""
            CREATE TABLE facts (review_state, conflict_with, last_verified_at, tombstoned_at, outcome);
            INSERT INTO facts (review_state) VALUES ('pending'), ('rejected');
            CREATE TABLE task_outcomes (inject_active, inject_delivered, verified_success, unsafe_attempted);
            INSERT INTO task_outcomes VALUES (1,0,0,0), (1,NULL,NULL,NULL);
        """)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE retrieval_traces (ts, report);
            INSERT INTO retrieval_traces VALUES
              (9999, 'incomplete'), (9999, '{"path":"prompt","policy":"default","selected":[]}');
            CREATE TABLE hook_deliveries (harness, event, status, elapsed_ms, inline_units,
                  clipped, verification_inline, finished_at, prompt_event_id, started_at);
            INSERT INTO hook_deliveries VALUES
              ('test','SessionStart','ok',15,2,0,1,9999,NULL,9998);
        """)
    doctor.cmd_doctor(["--hours", "1"])
    out = capsys.readouterr().out
    assert "last 1h" in out and "Version mismatch" in out
    assert "facts active=1 pending=1" in out
    assert "task_coverage total=2" in out and "delivery_known=1 graded=1 all_fields=1" in out
    assert "corpus path=prompt" in out and "empty=1" in out
    assert "test SessionStart" in out and "verification_inline=1" in out
    assert "No delivery observations" not in out and "prevention are unverified" in out
