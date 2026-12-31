"""Client policy contracts against synthetic facts only."""
import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone

import pytest

from gaius import facts, health, landscape, rankd, traces
from gaius.context_policy import PromptPolicy, resolve
from tests.test_traces import inject, isolated  # noqa: F401

NOW = datetime(2026, 5, 1, tzinfo=timezone.utc)


def assess(text, *, query="queue failure", client="codex", cosine=None, **metadata):
    fact = dict(fact_text=text, fact_type="structural", is_inference=0)
    fact.update(metadata)
    return PromptPolicy(client, query).assess(fact, cosine, NOW)


def test_automatic_policies_are_prompt_only():
    env = dict(GAIUS_HOOK_HARNESS="claude", GAIUS_HOOK_ACTIVE="1")
    assert resolve(None, env, prompt=True) == "classic"
    env["GAIUS_CONTEXT_POLICY"] = "adaptive"
    assert resolve(None, env, prompt=True) == "claude"
    assert resolve(None, env, prompt=False) == "classic"
    assert resolve(None, dict(env, GAIUS_HOOK_ACTIVE="0"), prompt=True) == "classic"
    assert resolve(None, dict(env, GAIUS_HOOK_HARNESS="other"), prompt=True) == "classic"
    assert resolve(None, dict(env, GAIUS_CONTEXT_POLICY="typo"), prompt=True) == "classic"
    env.update(GAIUS_CONTEXT_POLICY="classic", GAIUS_CLAUDE_CONTEXT_POLICY="codex")
    assert resolve(None, env, prompt=True) == "codex"
    assert resolve("classic", env, prompt=True) == "classic"
    assert resolve("claude", {}, prompt=False) == "claude"


@pytest.mark.parametrize("status", [
    "status ARCHIVED", "STATE=revoked", "Status: expired", "status=superseded",
    "valid_until=2026-05-01", "expires: 2026-05-01T01:00:00+01:00",
    "expires_at=2026-04-30T23:59:59Z", "expires_at=2026-05-01T09:00:00+0900",
])
def test_explicit_inactive_beats_good_relevance(status):
    assert assess("queue failure " + status, cosine=.95) == "inactive"


@pytest.mark.parametrize("detail", [
    "archived logs", "investigate expired certificates", "status: active",
    "expires=2026-05-01T00:00:01Z", "expires=2026-02-31", "expires=2026-05-01T09:10:00+0900",
    "certificate status expired triggers renewal",
])
def test_prose_and_unexpired_records_remain_available(detail):
    assert assess("queue failure " + detail) == "strong"


def test_freshness_requires_new_evidence():
    dates = dict(first_seen="2025-01-01", last_seen="2026-04-30")
    assert assess("queue failure", **dates) == "strong"
    assert assess("queue failure", fact_type="live", **dates) == "stale"
    assert assess("queue failure", is_inference=1, **dates) == "stale"
    assert assess("queue failure", fact_type="live") == "stale"
    assert assess("queue failure", fact_type="live", last_verification_result="pass",
                  last_verified_at="2026-04-30", **dates) == "strong"


def test_exact_labels_outrank_generic_words_and_semantics():
    query = "Queue failure tenant=red region: eu-west"
    assert assess("tenant=red region=eu-west", query=query) == "unrelated"
    assert assess("queue tenant=red region=eu-west", query=query) == "strong"
    assert assess("tenant=red region=eu-west", query="tenant=red region=eu-west") == "strong"
    assert assess("queue failure region=eu-west-2", query=query, cosine=.95) == "scope_mismatch"
    assert assess("queue failure tenant=redbird", query=query) == "scope_mismatch"
    assert assess("queue failure tenant=redbird", query=query+" tenant=redbird") == "strong"
    assert assess("site terra lane blue", query="site Terra lane green") == "scope_mismatch"
    assert assess("please check all of that", query="please check all of this") == "unrelated"
    assert assess("QUEUE FAILURE.") == "strong"
    assert assess("queue", query="queue queue") == "strong"
    assert assess("queue timeout") == "partial"
    assert assess("queue timeout", client="claude") == "weak_match"
    assert assess("backlog outage", cosine=.65) == "strong"
    assert assess("backlog outage", cosine=.64) == "unrelated"


def test_natural_language_and_compound_hostnames():
    assert assess("site is down", query="site is down") == "strong"
    assert assess("site alpha outage triage", query="site outage triage") == "strong"
    assert assess("why did backups stop", query="why did redis fail") == "unrelated"
    assert assess("db-01 disk alerts", query="check IO on db-01") == "strong"
    assert assess("db-02 disk alerts", query="check IO on db-01") == "unrelated"
    assert assess("cluster=db-01 disk alerts", query="cluster=db-01 cache failure") == "unrelated"
    for client in ("codex", "claude"):
        assert assess("tenant=blue site design guidelines", query="tenant=blue site outage",
                      client=client) == "unrelated"
        assert assess("tenant=blue outage response", query="tenant=blue site outage",
                      client=client) == "strong"


@pytest.mark.parametrize("client,cutoff", [("codex", .50), ("claude", .85)])
def test_second_slot_requires_two_strong_matches_close_in_priority(client, cutoff):
    p = PromptPolicy(client, "test")
    assert p.admits_slot("strong", 1)
    assert p.admits_slot("strong", cutoff)
    assert not p.admits_slot("strong", cutoff-.01)
    assert not p.admits_slot("strong", 1.1)
    assert not p.admits_slot("partial", 1)


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_filter_before_slots_keep_tied_revisions_and_honor_limits(isolated, capsys, client):
    with closing(facts.init_db()) as db:
        db.execute("UPDATE facts SET conflict_with=NULL,last_verification_result='pass'")
        db.executemany("UPDATE facts SET fact_text=? WHERE id=?", [
            ("widget status=archived", 1), ("widget tenant=other", 2),
            ("widget tenant=rose revision 2", 3), ("widget tenant=rose revision 4", 4)])
        db.commit()

    def select(*args):
        landscape.cmd_inject(["--task", "widget tenant=rose", "--no-semantic", "--budget", "1200",
                              "--no-always-skills", "--context-policy", client, *args])
        capsys.readouterr()
        return traces.read_trace(isolated)["corpus"]

    c = select()
    assert c["requested_limit"] == 8 and c["limit"] == 2 and c["policy"] == "uncontested"
    assert c["counts"]["inactive"] == c["counts"]["scope_mismatch"] == 1
    assert {row["id"] for row in c["selected"]} == {3, 4}
    assert all(row["match"] == "strong" for row in c["selected"])
    assert "rose" not in json.dumps(c)
    assert traces.cmd_explain([]) == 0
    assert f"context={client} limit=2" in capsys.readouterr().out
    assert len(select("--corpus-limit", "1")["selected"]) == 1
    assert select("--corpus-limit", "0")["path"] == "disabled"
    assert len(select("--context-policy", "classic")["selected"]) == 4


def test_checked_policy_stays_strict_and_partial_matches_do_not_fill(isolated, capsys):
    inject("--context-policy", "codex", "--fact-policy", "checked")
    trace = traces.read_trace(isolated)
    c = trace["corpus"]
    assert c["policy"] == "checked" and c["counts"]["policy_filtered"] == 3
    assert not c["selected"] and c["counts"]["weak_match"] == 1
    inject("--task", "widget", "--context-policy", "codex", "--fact-policy", "checked")
    assert [r["id"] for r in traces.read_trace(isolated)["corpus"]["selected"]] == [1]
    inject("--context-policy", "codex")
    assert traces.read_trace(isolated)["corpus"]["counts"]["weak_match"] == 2
    inject("--context-policy", "claude")
    assert not traces.read_trace(isolated)["corpus"]["selected"]
    trace["corpus"]["context_policy"] = "untrusted"
    with pytest.raises(ValueError):
        traces._format_trace(trace)


def test_plain_task_ignores_unused_skill_in_hook_environment(isolated, monkeypatch):
    monkeypatch.setenv("GAIUS_HOOK_ACTIVE", "1")
    monkeypatch.setenv("GAIUS_HOOK_HARNESS", "codex")
    inject("--task-skill", "unknown")
    assert traces.read_trace(isolated)["corpus"]["context_policy"] == "classic"


def test_duplicate_of_seen_fact_consumes_one_slot(isolated):
    with closing(facts.init_db()) as db:
        db.execute("UPDATE facts SET fact_text='widget retries one', conflict_with=NULL,"
                   "last_verification_result='pass' WHERE id IN (1,2)")
        db.execute("UPDATE facts SET fact_text='widget retries two' WHERE id=4")
        rows = landscape._corpus_entries(db, None, None)
    first = next(row for row in rows if row["fact_id"] == 1)
    seen = {landscape._corpus_key(landscape._fact_text(first))}
    selected, counts = landscape._rank_facts(
        rows, {}, task="widget retries", seen=seen, limit=2, budget=1200, cap=None,
        context_policy="codex", policy="uncontested")
    assert [r["entry"]["fact_id"] for r in selected] == [4]
    assert counts["session_dedup"] == counts["duplicate"] == 1
    # Rollback preserves the old per-row behavior even with the same cap.
    classic, counts = landscape._rank_facts(
        rows, {}, task="widget retries", seen=seen, limit=2, budget=1200, cap=None,
        context_policy="classic", policy="uncontested")
    assert not classic and counts["session_dedup"] == 2


def test_aggregate_only_counts_known_categories():
    rows = [{"context_policy": "codex", "counts": {"inactive": 3, "unrelated": True, "secret": 3}},
            {"context_policy": ["unknown"]}, {"context_policy": "claude", "limit": 8},
            {"context_policy": "codex", "selected": [{}, {}, {}]}, {}]
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE retrieval_traces(prompt_event_id, ts, report)")
        db.executemany("INSERT INTO retrieval_traces VALUES (?,1,?)",
                       [(i, json.dumps({"path": "direct", "selected": []} | r)) for i, r in enumerate(rows)])
        metrics, _ = health._traces(db, 0, 2, defaultdict(list))
    groups = metrics["context_policies"]
    assert metrics["invalid"] == 3
    assert groups["codex"]["excluded"]["inactive"] == 3
    assert groups["codex"]["excluded"]["unrelated"] == 0
    assert groups["classic"]["empty"] == groups["codex"]["completed"] == 1
    assert "unknown" not in json.dumps(groups) and "secret" not in json.dumps(groups)


@pytest.mark.parametrize("patch", [{"context_policy": "other"}, {"context_policy": []},
                                   {"limit": 3}, {"policy": "standard"}])
def test_rank_request_contract(patch):
    opts = dict(task="queue failure", seen=[], policy="uncontested", limit=2, budget=500,
                cap=None, context_policy="codex")
    with pytest.raises(ValueError):
        rankd._validate(dict(options=opts | patch, vector=None))
