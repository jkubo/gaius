import json
import sqlite3
import sys
import tomllib
from pathlib import Path

from gaius import __version__, _core, doctor


def test_version_tracks_source_manifest():
    project = Path(__file__).parents[1] / "pyproject.toml"
    assert __version__ == tomllib.loads(project.read_text())["project"]["version"]


def test_package_metadata_names_no_personal_address():
    # PyPI shows this field to everyone, and a published version cannot be changed.
    project = Path(__file__).parents[1] / "pyproject.toml"
    data = tomllib.loads(project.read_text())["project"]
    people = data["authors"] + data.get("maintainers", [])
    assert all(p.get("email", "").endswith("@users.noreply.github.com") for p in people)


def test_no_database_creation_or_claims_of_healthy_delivery(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "missing.db")
    monkeypatch.setenv("GAIUS_TELEMETRY_DB", str(tmp_path / "missing-telemetry.db"))
    monkeypatch.setattr(sys, "argv", ["gaius", "doctor", "--json"])
    _core.main()
    data = json.loads(capsys.readouterr().out)
    assert data["delivery"] is None and data["facts"] is None
    assert list(tmp_path.iterdir()) == []


def test_delivery_latency_includes_failures_but_not_short_prompts():
    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE hook_deliveries (harness, event, status, elapsed_ms, inline_units,
                  clipped, verification_inline, finished_at, prompt_event_id, started_at)""")
    for status, latency, units in [("ok", 323, 100), ("timeout", 8000, 0),
                                   ("short", 1, 0), ("started", None, None)]:
        db.execute("""INSERT INTO hook_deliveries VALUES
                      ('codex','UserPromptSubmit',?,?,?,0,0,?,NULL,10)""",
                   (status, latency, units, 11 if latency else None))
    row, = doctor.delivery_report(db, 1)
    assert row["p50_ms"] == 323 and row["p95_ms"] == 8000
    assert row["attempts"] == 4 and row["emitted_inline"] == 1
    assert row["outcomes"]["started"] == 1
    assert row["verification_inline"] is None
    assert doctor.delivery_report(db, 50) == []


def test_a_reason_after_error_counts_as_one_error():
    from gaius import health

    reason = "error: startup lookup failed 3 times"
    runtime = "error: XDG_RUNTIME_DIR is unset; /run/user/1000 is missing"
    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE hook_deliveries (harness, event, status, elapsed_ms, inline_units,
                  clipped, verification_inline, finished_at, prompt_event_id, started_at)""")
    for status, latency in ((reason, 600), (runtime, 700)):
        db.execute("""INSERT INTO hook_deliveries VALUES
                      ('grok','SessionStart',?,?,0,0,0,50,NULL,10)""", (status, latency))
    row, = doctor.delivery_report(db, 1)
    assert row["outcomes"] == {"error": 2}
    assert reason not in row["outcomes"] and runtime not in row["outcomes"]
    assert row["timed_attempts"] == 2 and row["p50_ms"] == 600

    health_db = sqlite3.connect(":memory:")
    health_db.execute("""CREATE TABLE hook_deliveries (
        harness, event, status, started_at, finished_at, elapsed_ms, inline_units, clipped,
        prompt_event_id)""")
    for status, latency in ((reason, 600), (runtime, 700)):
        health_db.execute("""INSERT INTO hook_deliveries VALUES
                             ('grok','SessionStart',?,10,20,?,0,0,NULL)""", (status, latency))
    groups, _ = health._delivery(health_db, 0, 100, {}, {})
    got = groups[0]
    assert got["errors"] == 2 and got["unknown"] == 0 and got["eligible"] == 2


def test_delivered_rows_count_as_emitted_inline():
    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE hook_deliveries (harness, event, status, elapsed_ms, inline_units,
                  clipped, verification_inline, finished_at, prompt_event_id, started_at)""")
    for n in range(3):
        db.execute("""INSERT INTO hook_deliveries VALUES
                      ('grok','UserPromptSubmit','delivered',10,8,0,0,?,NULL,?)""",
                   (100.0 + n, 90.0 + n))
    row, = doctor.delivery_report(db, 1)
    assert row["emitted_inline"] == 3
    assert row["outcomes"]["delivered"] == 3
    assert row["p50_ms"] == 10
