"""Read-only health samples. Fixtures never connect to a real rank worker."""
from contextlib import closing
from copy import deepcopy
import json
import sqlite3

import pytest

from gaius import health, rankd


NOW = 1_800_000_000
HOUR = 3600
DAY = 24 * HOUR
CANARY = "private-prompt-or-identity"


@pytest.fixture(autouse=True)
def clock_and_worker(monkeypatch):
    monkeypatch.setattr(health.time, "time", lambda: NOW)
    monkeypatch.setattr(rankd, "_request", lambda message: {
        "state": "warm", "hits": 11, "loads": 2, "entries": 55, "metadata": CANARY})


@pytest.fixture
def stores(tmp_path):
    facts, telemetry = tmp_path / "facts.db", tmp_path / "telemetry.db"
    with closing(sqlite3.connect(facts)) as db:
        db.executescript("""
            CREATE TABLE facts (review_state, conflict_with, last_verified_at, tombstoned_at, outcome);
            INSERT INTO facts VALUES ('pending','x',NULL,NULL,NULL),('rejected',NULL,NULL,NULL,NULL),
                                     ('confirmed',NULL,1,NULL,NULL);
            CREATE TABLE task_outcomes (inject_active, inject_delivered, verified_success, unsafe_attempted);
            INSERT INTO task_outcomes VALUES(1,1,1,0), (0,NULL,NULL,NULL);
        """)
    with closing(sqlite3.connect(telemetry)) as db:
        db.executescript("""
            CREATE TABLE prompt_events (id INTEGER PRIMARY KEY, ts, skip_reason);
            CREATE TABLE retrieval_traces (prompt_event_id INTEGER PRIMARY KEY, ts, report);
            CREATE TABLE enforcement_events (ts, session_id, check_name, result);
            CREATE TABLE hook_deliveries (harness, event, status, elapsed_ms, inline_units,
                  clipped, verification_inline, finished_at, prompt_event_id, started_at);
        """)
        yield facts, telemetry, db


def _hook(db, status, ms=100, *, ident=None, harness="codex", event="UserPromptSubmit",
          start=NOW-100, clip=0):
    db.execute("INSERT INTO hook_deliveries VALUES (?,?,?,?,?,?,?,?,?,?)",
               (harness, event, status, ms, 250 if status == "ok" else 0,
                clip, 0, start + 10 if status != "started" else None, ident, start))


def _trace(db, ident, *, path="warm", selected=None, ts=NOW-50, **kwargs):
    report = dict(path=path, policy="standard", elapsed_ms=600, memory_ms=300,
                  embedding_ms=100, selected=selected or [], semantic="available", ignored=CANARY)
    report.update(kwargs)
    db.execute("INSERT INTO retrieval_traces VALUES (?,?,?)", (ident, ts, json.dumps(report)))
    db.execute("INSERT INTO prompt_events VALUES (?,?,NULL)", (ident, ts))


def _codes(report, past=()):
    return {alert["code"] for alert in health.assessment(report, past)}


def test_no_storage_created_and_worker_absent(tmp_path, monkeypatch):
    def offline(message):
        raise OSError(CANARY)

    monkeypatch.setattr(rankd, "_request", offline)
    out = health.sample(tmp_path / "missing", tmp_path / "missing2")
    assert out["facts"] is out["delivery"] is out["retrieval"] is None
    assert out["worker"]["state"] == "offline"
    assert out["stages"]["other"] == {"n": 0, "p50_ms": None, "p95_ms": None}
    assert _codes(out) == {"facts_unavailable", "no_delivery", "no_traces"}
    assert list(tmp_path.iterdir()) == []
    assert CANARY not in json.dumps(out, allow_nan=False)


def test_skip_exclusion_failure_denominators_and_private_labels(stores):
    facts, tel, db = stores
    for status in ("short", "command", "dedup"):
        _hook(db, status, 1)
    _hook(db, "started", None, start=NOW-2)
    _hook(db, "started", None)
    _hook(db, "ok", 800, clip=1, ident=1)
    _hook(db, "timeout", 8000)
    _hook(db, "no_match", 1400)
    _hook(db, "error", 600)
    _hook(db, "timeout", 9999, start=NOW-DAY)
    _hook(db, "timeout", 9999, start=NOW+10)
    _hook(db, "ok", 500, harness="grok", event="SessionStart")
    _hook(db, CANARY, harness=CANARY, event=CANARY)
    db.execute("INSERT INTO enforcement_events VALUES (?,?,?,?)", (NOW-10, CANARY, "unknown", "block"))
    db.commit()
    old = [p.read_bytes() for p in (facts, tel)]
    out = health.sample(facts, tel)
    assert old == [p.read_bytes() for p in (facts, tel)]
    assert out["facts"] == dict(active=2, pending=1, conflicted=1, recorded_checks=1)
    assert out["task_coverage"]["all_fields"] == 1
    assert out["block_events"]["unclassified"] == 1
    assert out["worker"] == dict(state="warm", hits=11, loads=2, entries=55)
    by_harness = {r["harness"]: r for r in out["delivery"]}
    assert by_harness["grok"]["p50_ms"] == 500
    assert by_harness["other"]["timeout_rate"] is None
    row = by_harness["codex"]
    assert row["attempts"] == 9 and row["eligible"] == 5 and row["skipped"] == 3
    assert row["pending"] == row["interrupted"] == 1
    assert row["timed_attempts"] == 4 and row["p50_ms"] == 800 and row["p95_ms"] == 8000
    assert row["error_rate"] == .4 and row["timeout_rate"] == .2
    assert row["clip_rate"] == row["inline_rate"] == row["linked_rate"] == .2
    assert CANARY not in json.dumps([out, health.assessment(out, [])], allow_nan=False)


def test_trace_population_evidence_and_matched_residuals(stores):
    facts, tel, db = stores
    _trace(db, 1, ts=NOW-90, selected=[
        {"id": 9, "text": CANARY, "evidence": dict(verification="passed", sessions=4,
                                                    agents=2, model_families=2, conflict=True)},
        {"evidence": dict(verification="failed", conflict=True)},
        {"evidence": dict(verification=CANARY)}])
    _trace(db, 2, path="direct", semantic="unavailable", elapsed_ms=1000, fallback="stale")
    _trace(db, 3, path="direct", elapsed_ms=2000, semantic="disabled")
    _trace(db, 4, path="disabled")
    _trace(db, 5, path="unavailable")
    _trace(db, 6, path=CANARY)
    _trace(db, 7, ts=NOW-DAY)
    db.execute("INSERT INTO retrieval_traces VALUES (8, ?, 'invalid')", (NOW-10,))
    db.execute("INSERT INTO prompt_events VALUES (8, ?, 'short')", (NOW-10,))
    _hook(db, "ok", 1300, ident=1)
    _hook(db, "ok", 1900, ident=1)  # repeated links must not double-count timing.
    _hook(db, "no_match", 5000, ident=2)
    _hook(db, "timeout", 8000, ident=3)
    db.commit()
    out = health.sample(facts, tel)
    r = out["retrieval"]
    assert (r["traces"], r["eligible"], r["completed"], r["invalid"]) == (5, 4, 3, 2)
    assert r["first_ts"] == NOW-90 and r["last_ts"] == NOW-50
    assert r["worker_attempts"] == 2 and r["fallback_rate"] == .5
    assert r["fallback_reasons"]["stale"] == 1
    assert r["empty"] == 2 and r["empty_rate"] == pytest.approx(2/3)
    assert r["trace_coverage"] == pytest.approx(5/6) and r["traced_prompts"] == 5
    assert r["failed"] == r["unverified"] == r["multiple_agents"] == 1
    assert r["multiple_sessions"] == r["multiple_model_families"] == 1
    assert r["conflicted"] == r["at_risk"] == 2
    assert r["semantic_unavailable_rate"] == .5
    assert out["stages"]["corpus"] == dict(n=3, p50_ms=1000, p95_ms=2000)
    assert out["stages"]["embedding"]["n"] == 2
    assert out["stages"]["warm"]["n"] == 1
    assert out["stages"]["memory"]["n"] == 3
    assert out["stages"]["other"] == dict(n=2, p50_ms=300, p95_ms=3600)
    assert out["attribution"] == dict(n=2, slow=1, other=1, embedding=0, memory=0, corpus=0)
    assert _codes(out) == {"evidence_risk"}
    assert CANARY not in json.dumps([out, health.assessment(out, [])], allow_nan=False)


def test_delivered_is_shown_and_not_unknown():
    db = sqlite3.connect(":memory:")
    db.execute("""CREATE TABLE hook_deliveries (
        harness, event, status, started_at, finished_at, elapsed_ms, inline_units, clipped,
        prompt_event_id)""")
    db.execute("""INSERT INTO hook_deliveries VALUES
                  ('grok','UserPromptSubmit','delivered',50,60,50,250,0,NULL)""")
    groups, _ = health._delivery(db, 0, 100, {}, {})
    row = groups[0]
    assert row["unknown"] == 0
    assert row["eligible"] == 1
    assert row["emitted_inline"] == 1
    assert row["ok"] == 0


def test_bad_worker_and_malformed_trace_do_not_poison_other_aggregates(stores, monkeypatch):
    facts, tel, db = stores
    monkeypatch.setattr(rankd, "_request", lambda message: {"state": CANARY, "entries": CANARY})
    _trace(db, 1, elapsed_ms=float("inf"), memory_ms=CANARY, embedding_ms=-1)
    _trace(db, 2, selected=[CANARY])
    _hook(db, "ok", ident=1)
    db.commit()
    out = health.sample(facts, tel)
    assert out["stages"]["corpus"]["n"] == out["attribution"]["n"] == 0
    assert out["delivery"][0]["timed_attempts"] == 1
    assert out["retrieval"]["invalid"] == 1
    assert CANARY not in json.dumps(out, allow_nan=False)


def test_trace_retention_limited_to_seven_days(stores):
    facts, tel, db = stores
    _trace(db, 1, ts=NOW - 8*DAY)
    _trace(db, 2, ts=NOW - 5*DAY)
    db.commit()
    result = health.sample(facts, tel, hours=240)["retrieval"]
    assert result["traces"] == 1 and result["trace_coverage"] == .5


def test_operational_thresholds_require_sample_size(stores):
    facts, tel, db = stores
    for i in range(1, 21):
        _hook(db, "timeout" if i <= 2 else "ok", 8100, clip=i <= 2)
        _trace(db, i, path="direct", fallback="worker_error", semantic="unavailable")
    db.commit()
    report = health.sample(facts, tel)
    assert _codes(report) == {"timeouts", "clipping", "prompt_latency", "rank_fallback",
                              "embedding_unavailable", "empty"}
    report["delivery"][0]["eligible"] = 19
    assert _codes(report) == {"rank_fallback", "embedding_unavailable", "empty"}


@pytest.mark.parametrize("stage", ["other", "corpus", "embedding", "memory"])
def test_sustained_requires_independent_populated_days(stage):
    report = {"ts": NOW, "hours": 24, "attribution": dict(n=30, slow=5, **{stage: 3})}
    code = "profile_" + stage

    def ago(hours):
        return dict(deepcopy(report), ts=NOW-hours*HOUR)

    # Twenty-four hourly samples might be observing the very same slow prompt.
    history = [ago(h) for h in range(23, 0, -1)]
    assert code not in _codes(report, history)
    assert code not in _codes(report, [ago(48), ago(23)])
    assert code not in _codes(report, [ago(55), ago(24)])
    assert code in _codes(report, [ago(49), ago(25), *history])
    for short in (dict(n=29), dict(n=101), dict(slow=4), {stage: 2}):
        prior = ago(24)
        prior["attribution"].update(short)
        assert code not in _codes(report, [ago(48), prior])
