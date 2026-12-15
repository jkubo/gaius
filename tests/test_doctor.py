import json
import sqlite3
import sys
import tomllib
from pathlib import Path

from gaius import __version__, _core, doctor


def test_version_tracks_source_manifest():
    project = Path(__file__).parents[1] / "pyproject.toml"
    assert __version__ == tomllib.loads(project.read_text())["project"]["version"]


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
