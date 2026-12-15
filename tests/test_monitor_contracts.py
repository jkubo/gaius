"""Exercise diagnostic CLI and partial-store behavior using local fixtures."""
from contextlib import closing
import json
import sqlite3

import pytest

from gaius import _core, domain_advice, health, monitor, rankd, search, telemetry


NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def local_state(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(telemetry, "_DB_PATH", tmp_path / "telemetry.db")
    monkeypatch.setattr(_core, "_gaius_cfg", {})
    monkeypatch.setattr(monitor.time, "time", lambda: NOW)
    monkeypatch.setattr(rankd, "_request", lambda request: {"state": "warm"})


def test_notify_requires_record_and_private_history(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", "relative")
    path = monitor._path()
    assert path == tmp_path / ".local/state/gaius/health.db"
    with pytest.raises(SystemExit) as exc:
        monitor.cmd_monitor(["--notify"])
    assert exc.value.code == 2 and not path.exists()
    assert "--notify requires --record" in capsys.readouterr().err
    path.parent.mkdir(parents=True)
    path.symlink_to(tmp_path / "missing")
    assert monitor.cmd_monitor(["--latest", "--json"]) == 2
    assert capsys.readouterr().out == ""


def test_invalid_saved_rows_rejected_before_any_history_output(tmp_path, monkeypatch, capsys):
    metrics = monitor.code_metrics(tmp_path)
    monkeypatch.setattr(monitor, "code_metrics", lambda package: metrics)
    with closing(sqlite3.connect(_core.DB_PATH)) as db:
        db.execute("CREATE TABLE facts(id, domain, fact_text)")
    report = monitor.collect([])
    assert report["domains"]["status"] == "ok"
    assert "advice_unavailable" not in {a["code"] for a in report["alerts"]}
    path = monitor._path()
    monitor._save(path, dict(report, ts=NOW - 3600))
    for change in (dict(schema="synthetic-detail"), dict(domains=["synthetic-detail"]),
                   dict(delivery={}), dict(alerts={}),
                   dict(alerts=[dict(severity="bad", message="synthetic-detail")])):
        monitor._save(path, dict(report, **change))
        for args in (["--latest", "--json"], ["--history", "2"], ["--record"]):
            assert monitor.cmd_monitor(args) == 2
            result = capsys.readouterr()
            assert result.out == ""
            assert "valid sample" in result.err and "synthetic-detail" not in result.err


def test_managed_hooks_distinguish_content_and_executability(tmp_path):
    package = tmp_path / "src/gaius"
    hooks = tmp_path / "hooks"
    install = tmp_path / "bin"
    for directory in (package, hooks, install):
        directory.mkdir(parents=True)
    for name in ("gaius-hook-emit", "gaius-inject-session-start", "gaius-inject-prompt",
                 "gaius-inject-grok", "gaius-egress-guard"):
        (hooks / name).write_text("same")
        (install / name).write_text("same")
        (install / name).chmod(0o700)
    (package / "hook_observer.py").write_text("pass")
    (install / "gaius_hook_observer.py").write_text("pass")
    assert monitor._drift(package, install) == []
    (install / "gaius-hook-emit").chmod(0o600)
    (install / "gaius-inject-prompt").write_text("different")
    assert set(monitor._drift(package, install)) == {"gaius-hook-emit", "gaius-inject-prompt"}


def test_canary_rejects_wrong_search_results(monkeypatch):
    monkeypatch.setattr(search, "search_facts", lambda *args, **kwargs: [])
    assert monitor._canary() is False


def test_failed_optional_checks_and_desktop_still_record(monkeypatch, capsys):
    def unavailable(*args, **kwargs):
        raise OSError("synthetic-detail")

    monkeypatch.setattr(monitor, "_canary", unavailable)
    monkeypatch.setattr(domain_advice, "domain_advice", unavailable)
    monkeypatch.setattr(monitor.subprocess, "run", unavailable)
    with closing(sqlite3.connect(telemetry._DB_PATH)) as db:
        db.executescript("""
            CREATE TABLE hook_deliveries(harness,event,status,started_at,finished_at,
                                         elapsed_ms,inline_units,clipped,prompt_event_id);
            INSERT INTO hook_deliveries VALUES
                ('codex','UserPromptSubmit','timeout',1799999990,1799999998,8000,0,0,NULL);
        """)
    assert monitor.cmd_monitor(["--record", "--notify", "--check"]) == 1
    result = capsys.readouterr()
    assert "desktop notification unavailable" in result.err
    assert "codex UserPromptSubmit eligible=1 p95_ms=8000" in result.out
    assert "critical search_canary" in result.out
    assert "info advice_unavailable" in result.out
    assert monitor.cmd_monitor(["--latest", "--json"]) == 0
    saved = capsys.readouterr().out
    assert "synthetic-detail" not in result.out + result.err + saved
    report = json.loads(saved)
    assert report["canary"] is False and report["domains"]["status"] == "unavailable"
    assert report["retrieval"] is None and report["delivery"][0]["timeout"] == 1


@pytest.mark.parametrize("hours", [False, 0, -1, 8761, float("nan")])
def test_invalid_health_windows_are_refused(hours):
    with pytest.raises(ValueError):
        health.sample(None, None, hours=hours)


def test_legacy_trace_store_keeps_counts_without_claiming_coverage(monkeypatch):
    def failed_diagnosis(*args):
        raise sqlite3.OperationalError("partial store")

    monkeypatch.setattr(health.doctor, "diagnose", failed_diagnosis)
    with closing(sqlite3.connect(telemetry._DB_PATH)) as db:
        db.execute("CREATE TABLE retrieval_traces(prompt_event_id, ts, report)")
        db.execute("INSERT INTO retrieval_traces VALUES (1, ?, ?)",
                   (NOW, json.dumps({"path": "direct", "selected": [], "fallback": "unknown"})))
        db.commit()
    report = health.sample(_core.DB_PATH, telemetry._DB_PATH)
    assert report["facts"] is report["delivery"] is report["attribution"] is None
    retrieval = report["retrieval"]
    assert retrieval["direct"] == retrieval["fallback_reasons"]["other"] == 1
    assert retrieval["prompt_events"] is retrieval["trace_coverage"] is None


def test_assessment_uses_independent_thresholds_and_fixed_labels():
    row = dict(eligible=20, harness="synthetic-detail", event="UserPromptSubmit",
               timed_attempts=19, p95_ms=7000, error_rate=.2, clip_rate=.2)
    retrieval = dict(traces=20, prompt_events=25, trace_coverage=.8, eligible=20,
                     unavailable_rate=.05, selected=20, unverified_rate=.8)
    report = dict(facts={}, delivery=[None, row], retrieval=retrieval)
    alerts = health.assessment(report, [])
    assert {a["code"]: a["severity"] for a in alerts} == {
        "errors": "critical", "clipping": "warning", "corpus_unavailable": "warning",
        "unverified": "info",
    }
    assert "synthetic-detail" not in json.dumps(alerts)
    retrieval["trace_coverage"] = .79
    row["timed_attempts"] = 20
    codes = {a["code"] for a in health.assessment(report, [])}
    assert {"trace_coverage", "prompt_latency"} <= codes


def test_short_window_cannot_supply_a_missing_day_for_profiling():
    report = dict(ts=NOW, hours=24, attribution=dict(n=30, slow=5, memory=5))
    yesterday = dict(report, ts=NOW - 86400)
    earlier = dict(report, ts=NOW - 2 * 86400, hours=1)
    alerts = health.assessment(report, [earlier, yesterday])
    assert "profile_memory" not in {alert["code"] for alert in alerts}
    earlier["hours"] = 24
    alerts = health.assessment(report, [earlier, yesterday])
    assert "profile_memory" in {alert["code"] for alert in alerts}


def test_domains_without_stores_or_required_columns(capsys):
    assert domain_advice.domain_advice(None, None)["status"] == "facts_unavailable"
    with closing(sqlite3.connect(_core.DB_PATH)) as db:
        db.execute("CREATE TABLE facts(id, domain)")
    domain_advice.cmd_domains([])
    assert "Facts unavailable" in capsys.readouterr().out
    assert not telemetry._DB_PATH.exists()


def test_domain_output_counts_only_valid_slots_and_requires_ratio(monkeypatch, capsys):
    monkeypatch.setattr(_core, "_gaius_cfg", {
        "domain_advice": {"theme_keywords": {"dns": [None, "invalid term"]}}
    })
    with closing(sqlite3.connect(_core.DB_PATH)) as db:
        db.execute("CREATE TABLE facts(id INTEGER PRIMARY KEY, domain, fact_text, sessions)")
        for i in range(1, 51):
            name = "general" if i <= 40 else "storage"
            topic = "dns resolver cname" if i <= 10 else "other"
            db.execute("INSERT INTO facts VALUES (?,?,?,?)",
                       (i, name, f"{topic} case{i}", json.dumps([f"origin-{i % 5}"])))
        db.execute("INSERT INTO facts VALUES (51, 'general', '123 456', NULL)")
        db.commit()
    corpus = domain_advice.domain_advice(_core.DB_PATH, None)
    assert corpus["corpus"]["excluded"] == 1 and corpus["branches"][0]["facts"] == 10
    assert corpus["exposure"]["status"] == "unavailable"

    with closing(sqlite3.connect(telemetry._DB_PATH)) as db:
        db.executescript("""
            CREATE TABLE retrieval_traces(prompt_event_id, ts, report);
            CREATE TABLE hook_deliveries(prompt_event_id, event, status, session_hash,
                                         finished_at, clipped, selected_units, inline_units);
        """)
        for i in range(21):
            db.execute("INSERT INTO hook_deliveries VALUES (?, 'UserPromptSubmit', 'ok', ?, ?, 0, 6, 6)",
                       (i, f"recipient-{i // 4}", NOW))
            start = 41 + i % 2 * 5
            slots = [{"id": n} for n in range(start, start + 5)] + [{"id": True}]
            db.execute("INSERT INTO retrieval_traces VALUES (?, ?, ?)",
                       (i, NOW, json.dumps({"selected": slots if i < 20 else None})))
        db.commit()
        report = domain_advice.domain_advice(_core.DB_PATH, telemetry._DB_PATH, hours=240)
        exposure = report["exposure"]
        assert exposure["window_hours"] == 168 and exposure["full_prompts"] == 21
        assert exposure["linked_prompts"] == exposure["traced_prompts"] == 20
        assert exposure["mapped_slots"] == 100 and exposure["selected_slots"] == 120
        domain_advice.cmd_domains([])
        output = capsys.readouterr().out
        assert "Consider branching to dns from general" in output
        assert "Test recall for general" in output
        assert "Review duplicate results for storage" in output
        assert "recipient-" not in output and "origin-" not in output

        # Each session now sees 4 storage and 8 general facts. The storage
        # share exceeds its baseline by 13 points but is less than double.
        for i in range(20):
            start = 1 + i % 2 * 4
            ids = [41, 42, 43, 44, *range(start, start + 4)]
            db.execute("UPDATE retrieval_traces SET report=? WHERE prompt_event_id=?",
                       (json.dumps({"selected": [{"id": n} for n in ids]}), i))
        db.commit()
    result = domain_advice.domain_advice(_core.DB_PATH, telemetry._DB_PATH)
    assert result["exposure"]["status"] == "ok"
    assert result["rebalance"] == []
