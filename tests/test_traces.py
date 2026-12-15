"""The trace is local, text-free and linked to exactly one hook attempt."""
import io
import json
import sys
import time
from contextlib import closing

import pytest

from gaius import _core, doctor, facts, hook_observer, landscape, telemetry, traces


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    path = tmp_path / "telemetry.db"
    monkeypatch.setenv("GAIUS_TELEMETRY_DB", str(path))
    monkeypatch.setenv("GAIUS_RANK_CACHE", "0")
    monkeypatch.setenv("GAIUS_HANDOFF_DIR", str(tmp_path / "empty"))
    monkeypatch.setenv("GAIUS_CORPUS_LIMIT", "8")
    monkeypatch.setenv("GAIUS_FACT_POLICY", "standard")
    monkeypatch.delenv("GAIUS_TRACE", raising=False)
    monkeypatch.setattr(telemetry, "_DB_PATH", path)
    monkeypatch.setattr(telemetry, "_conn", None)
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(landscape, "MEMORY_DIR", None)
    monkeypatch.setattr(landscape, "INJECT_MIN_PRIORITY", 0)
    with closing(facts.init_db()) as db:
        db.executemany("""INSERT INTO facts
            (id, domain, fact_key, fact_text, fact_type, first_seen, review_state, conflict_with,
             last_verification_result, last_verified_at, agents, sessions, model_families)
            VALUES (?,'ops',?,?,'incident',datetime('now','-1 day'),'confirmed',?,?,datetime('now'),
                    '["author","reader"]','["first-session","second-session"]','["one","two"]')""",
                       [(i, f"private-{i}", f"widget line-{i}", conflict, result)
                        for i, (conflict, result) in enumerate(
                            [(None, "pass"), (None, "failed"), ("collision", "pass"), (None, None)], 1)])
        db.commit()
    yield path
    if telemetry._conn:
        telemetry._conn.close()


def inject(*extra):
    landscape.cmd_inject(["--task", "widget prompt-canary", "--no-semantic", "--budget", "2000",
                          "--no-always-skills", *extra])


def test_trace_reconstructs_score_and_hook_link(isolated, monkeypatch, capsys):
    monkeypatch.setenv("GAIUS_CONFIRMATION_BOOST_CAP", "1.01")
    attempt = hook_observer.begin("UserPromptSubmit", "codex", "private-session")
    monkeypatch.setenv("GAIUS_DELIVERY_ID", attempt)
    inject()
    assert "line-1" in capsys.readouterr().out
    hook_observer.finish(attempt, "ok", 0, 100, 60, "proof", True)
    assert traces.cmd_explain(["--json"]) == 0
    raw = capsys.readouterr().out
    assert all(v not in raw for v in ("widget", "private-", "prompt-canary", "first-session", "author", "line-"))
    result = json.loads(raw)
    assert result["delivery"]["clipped"] and result["delivery"]["harness"] == "codex"
    assert result["entries_injected"] == 4
    c = result["corpus"]
    assert c["counts"]["no_cosine"] == 4
    for item in c["selected"]:
        s = item["signals"]
        value = .3 * s["tfidf"] + .7 * s["bm25"]
        assert value == pytest.approx(s["blend"])
        for factor in ("phrase", "entity", "kind", "quality", "review", "freshness",
                       "domain", "support", "cap_factor"):
            value *= s[factor]
        assert value == pytest.approx(item["score"])
        assert value / item["tokens"] == pytest.approx(item["priority"])
        assert item["evidence"]["model_families"] == 2
    inject("--corpus-limit", "0")
    assert traces.read_trace(isolated)["delivery"] is None
    assert traces.read_trace(isolated, result["prompt_event_id"]) == result
    reports = {r["path"]: r for r in doctor.retrieval_report(telemetry._get_conn(), 0)}
    report = reports["direct"]
    assert report["conflicted"] == report["unverified"] == report["failed"] == 1
    assert report["selected"] == 4 and reports["disabled"]["empty"] == 1


@pytest.mark.parametrize(("policy", "ids"), [("standard", {1, 2, 3, 4}), ("uncontested", {1, 4}),
                                             ("checked", {1})])
def test_policies_and_limit_override_env(isolated, monkeypatch, policy, ids):
    monkeypatch.setenv("GAIUS_FACT_POLICY", policy)
    inject()
    trace = traces.read_trace(isolated)["corpus"]
    assert {r["id"] for r in trace["selected"]} == ids
    assert trace["counts"].get("policy_filtered", 0) == 4 - len(ids)
    monkeypatch.setenv("GAIUS_CORPUS_LIMIT", "0")
    inject("--corpus-limit", "1")
    assert len(traces.read_trace(isolated)["corpus"]["selected"]) == 1


def test_corpus_off_keeps_skills_and_skips_fact_db(isolated, monkeypatch, capsys):
    monkeypatch.setattr(landscape, "init_db", lambda **kw: pytest.fail("corpus accessed"))
    monkeypatch.setattr(landscape, "load_skills", lambda: [
        dict(name="base", body="keep this guidance", gate="always", tokens=6, fm={})])
    landscape.cmd_inject(["--budget", "2000", "--skills-budget", "200", "--corpus-limit", "0"])
    assert "keep this guidance" in capsys.readouterr().out
    assert traces.read_trace(isolated)["corpus"]["path"] == "disabled"


def test_optional_trace_and_failed_record_do_not_break_injection(isolated, monkeypatch, capsys):
    monkeypatch.setenv("GAIUS_TRACE", "0")
    inject()
    assert "line-1" in capsys.readouterr().out
    db = telemetry._get_conn()
    assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='retrieval_traces'").fetchone()
    db.execute("CREATE TABLE retrieval_traces(bad)")
    monkeypatch.delenv("GAIUS_TRACE")
    inject()
    assert "line-1" in capsys.readouterr().out
    assert db.execute("SELECT COUNT(*) FROM prompt_events").fetchone()[0] == 2


def test_expiry_and_record_bound(isolated):
    inject()
    db = telemetry._get_conn()
    db.execute("UPDATE retrieval_traces SET ts=0")
    db.commit()
    assert traces.read_trace(isolated) is None
    db.executemany("INSERT INTO retrieval_traces VALUES (?,?,?)",
                   ((i, time.time(), "{}") for i in range(2, 1003)))
    traces.record_trace(1003, {"counts": {}}, [])
    assert db.execute("SELECT COUNT(*), MIN(prompt_event_id) FROM retrieval_traces").fetchone()[:] == (1000, 4)


def test_explain_no_files_created(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(telemetry, "_DB_PATH", tmp_path / "missing.db")
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(sys, "argv", ["gaius", "explain", "--json"])
    with pytest.raises(SystemExit) as exc:
        _core.main()
    assert exc.value.code == 1
    assert capsys.readouterr().out.strip() == "null"
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("text", ["x" * 65537, "a" * 5000 + " credential-canary"])
def test_long_inputs_screened_before_truncation(isolated, monkeypatch, text, capsys):
    monkeypatch.setattr(landscape, "has_credential", lambda q: "credential-canary" in q)
    monkeypatch.setattr(landscape, "_daemon_embedding", lambda q: pytest.fail("embedding requested"))
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))
    landscape.cmd_inject(["--budget", "2000", "--task-stdin"])
    result = capsys.readouterr()
    assert not result.out and "canary" not in result.err and not isolated.exists()
