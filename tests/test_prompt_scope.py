"""Opt-in retrieval contracts. Keep tests independent of operator data and embeddings."""
from collections import Counter, defaultdict
from contextlib import closing
import json
import sqlite3

import pytest

from gaius import facts, health, landscape, rankd, traces
from gaius.context_policy import PromptPolicy, depth, resolve, trace_policy
from gaius.prompt_scope import Scope, requested_controls, revision
from tests.test_context_policy import assess
from tests.test_traces import isolated  # noqa: F401


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_opt_in_is_local_to_recognized_prompt_hooks(client):
    env = {"GAIUS_HOOK_ACTIVE": "1", "GAIUS_HOOK_HARNESS": client}
    assert resolve(None, env, prompt=True) == "classic"
    env["GAIUS_CONTEXT_POLICY"] = "adaptive"
    assert resolve(None, env, prompt=True) == client
    assert resolve(None, env, prompt=False) == "classic"
    assert resolve(None, dict(env, GAIUS_HOOK_HARNESS="unknown"), prompt=True) == "classic"
    env[f"GAIUS_{client.upper()}_CONTEXT_POLICY"] = "classic"
    assert resolve(None, env, prompt=True) == "classic"
    assert resolve(client, env, prompt=True) == client


@pytest.mark.parametrize("text, expected", [
    ("controls=read, write, and flush", ("read", "write", "flush")),
    ("Control: IO. Control=io control=disk", ("io", "disk")),
    ("under api and disk controls", ("api", "disk")),
    ("controls: a+b+c, env=stage", ("a", "b", "c")),
    ("control plane and user interface", ()),
    ("controls=one,two,three,four,five,six,seven,eight,nine,ten", tuple(
        "one two three four five six seven eight nine".split())),
])
def test_control_names_and_cardinality(text, expected):
    assert requested_controls(text.casefold()) == expected
    assert depth("codex", text) == (min(8, len(expected)) if expected else 2, min(8, len(expected)))
    assert depth("classic", text) == (8, 0)


def test_scope_atoms_and_phrases_are_bounded():
    q = Scope("site=purple env=production workload='batch jobs' controls=api,network")
    assert q.fields == {"site": {"purple"}, "environment": {"prod"}, "workload": {"batch jobs"}}
    assert q.bm25_terms() == ["control=api", "control=network", "site=purple",
                              "environment=prod", "env=prod"]
    assert len(Scope(" ".join(f"site=hub-{i}" for i in range(130))).bm25_terms()) == 48
    assert q.check("purple production batch jobs") == (None, True)
    assert q.check("purple.prod production batch jobs")[0] == "missing_scope"
    assert q.check("purple prod batch jobs-v2")[0] == "missing_scope"
    assert q.check("purple prod batch jobs env=qa")[0] == "scope_mismatch"
    assert q.check("site=purple site=blue prod batch jobs")[0] == "ambiguous"
    assert Scope("site alpha environment=prod").fields["site"] == {"alpha"}
    assert Scope("site outage narrative").fields == {}


def test_prose_and_quoted_alias_keep_dimensions_separate():
    q = 'For Willow in staging, what is the api ceiling on rapid export? We call this workload "batch export".'
    policy = PromptPolicy("claude", q)
    assert policy.scope.controls == ("api",)
    assert assess("Willow | stage | rapid export | api | 7 | rev 3 | active", query=q) == "strong"
    assert assess("willow | stage | batch export | api | rev 4 | archived", query=q) == "inactive"
    assert assess("willow | stage | batch export | api | rev 5 | revoked", query=q) == "inactive"
    assert assess("willow prod batch export api", query=q, cosine=.99) == "missing_scope"
    assert assess("willow stage batch export control=other api", query=q) == "control_mismatch"
    assert assess("willow stage batch export control=api control=other", query=q) == "control_mismatch"
    assert assess("willow stage batch export", query=q) == "control_mismatch"
    assert revision("rev 13") == 13
    assert revision("revision=7 was rev 6") is None
    assert revision("rev 1234567890") is None
    q = "Willow incident environment=stage. What is the limit for rapid export under api and disk controls?"
    assert assess("willow stage rapid export control=disk", query=q) == "strong"
    assert assess("willow stage rapid transport control=disk", query=q) == "missing_scope"
    assert assess("willow stage rapid export api disk", query=q) == "control_mismatch"
    simple = Scope('at willow in staging inspect workload "rapid export"')
    assert simple.controls == () and simple.fields["workload"] == {"rapid export"}
    assert assess("queue delay control=pool", query="queue delay controls: pool") == "strong"


def test_ambiguous_queries_and_repeated_controls_abstain():
    query = "site=red site=blue controls=api,disk"
    assert assess("site=red control=api", query=query) == "ambiguous"
    p = PromptPolicy("codex", "site=red controls=api,disk")
    assert not p.admits_slot("partial", 42, "control=disk")
    assert p.admits_slot("strong", 3, "control=api")
    assert not p.admits_slot("strong", 1, "control=api")
    assert not p.admits_slot("strong", 1, "control=other")
    assert p.admits_slot("strong", .01, "control=disk")


def test_label_values_cannot_fill_unrelated_dimensions():
    query = "site=red env=prod workload=capacity control=capacity"
    assert assess("site=red env=prod control=capacity", query=query) == "missing_scope"
    assert assess("site=red env=prod workload=capacity", query=query) == "control_mismatch"
    assert assess("workload=capacity env=prod control=capacity tenant=red", query=query) == "missing_scope"
    assert assess("site=red env=prod workload=capacity control=capacity", query=query) == "strong"


def test_invalid_or_legacy_trace_depth():
    legacy = {"selected": [{}, {}], "context_policy": "codex"}
    assert trace_policy(legacy) == ("codex", 2)
    assert trace_policy(dict(legacy, control_count=4, limit=3)) == ("codex", 3)
    for patch in ({"control_count": True}, {"control_count": -1}, {"control_count": 9},
                  {"control_count": 1}, {"control_count": 2, "limit": 4},
                  {"control_count": 1, "context_policy": "classic"}):
        with pytest.raises(ValueError):
            trace_policy(legacy | patch)


SCOPE = "site=fir env=prod workload=journal"
QUERY = SCOPE + " controls=cpu,disk,api"


def seed(rows):
    with closing(facts.init_db()) as db:
        db.execute("DELETE FROM facts")
        db.executemany("""INSERT INTO facts
            (id,domain,fact_key,fact_text,fact_type,first_seen,review_state)
            VALUES (?,'ops',?,?,'structural',datetime('now'),'confirmed')""",
            [(i, f"key-{i}", text) for i, text in enumerate(rows, 1)])
        db.commit()


def notes():
    return [f"{SCOPE} control={k} quota=7 revision=3" for k in ("disk", "api", "cpu")]


def select(path, client="codex", query=QUERY, budget=1500, limit=8):
    landscape.cmd_inject(["--task", query, "--budget", str(budget), "--context-policy", client,
                          "--no-semantic", "--no-always-skills", "--corpus-limit", str(limit)])
    return traces.read_trace(path)["corpus"]


@pytest.mark.parametrize("client", ["codex", "claude"])
def test_real_trace_and_health_hide_scope_and_show_exclusions(isolated, client):
    seed(notes() + [SCOPE + " control=cpu revision=2", SCOPE + " control=archive revision=9",
                    "site=elm env=prod workload=journal control=api", "site=fir workload=journal control=cpu",
                    "site=fir env=test workload=journal control=api"])
    c = select(isolated, client)
    assert {r["id"] for r in c["selected"]} == {1, 2, 3}
    assert c["control_count"] == c["limit"] == 3
    assert all(k not in json.dumps(c) for k in ("site=fir", "journal", "control=cpu"))
    assert "limit=3" in traces._format_trace(traces.read_trace(isolated))
    with closing(sqlite3.connect(isolated)) as db:
        now, = db.execute("SELECT max(ts) FROM retrieval_traces").fetchone()
        metrics, _ = health._traces(db, now - 60, now + 1, defaultdict(list))
    report = metrics["context_policies"][client]
    assert report["selected"] == 3 and report["completed"] == 1
    for reason in ("control_mismatch", "site_absent", "scope_mismatch", "missing_scope", "older_revision"):
        assert report["excluded"][reason] == 1


def test_prefilter_keeps_casefolded_matches_and_checks_word_boundaries(isolated):
    seed(["STRASSE queue duration", "substring strasse-2 queue duration", "other queue duration"])
    c = select(isolated, query="site=Straße queue duration")
    assert [r["id"] for r in c["selected"]] == [1]
    assert c["counts"]["site_absent"] == c["counts"]["missing_scope"] == 1
    assert c["counts"]["pool"] == 3
    assert Scope("site=one site=two queue").site is None


@pytest.mark.parametrize("budget,limit", [(1500, 2), (45, 8)])
def test_never_inject_a_truncated_group(isolated, budget, limit):
    seed(notes())
    c = select(isolated, budget=budget, limit=limit)
    assert not c["selected"] and c["counts"]["incomplete"] == 1


def test_missing_control_and_framing_cost_are_atomic(isolated):
    seed(notes()[:2])
    c = select(isolated)
    assert not c["selected"] and c["counts"]["incomplete"] == 1
    seed(notes())
    c = select(isolated)
    cost = sum(r["tokens"] for r in c["selected"])
    c = select(isolated, budget=cost + 1)
    assert c["counts"]["eligible"] == 3
    assert not c["selected"] and c["counts"]["incomplete"] == 1


def test_control_value_at_end_of_long_record_reaches_output(isolated, capsys):
    seed([SCOPE + " control=api " + "description " * 28 + "quota=791 revision=4"])
    c = select(isolated, query=SCOPE + " control=api")
    assert c["selected"] and "quota=791" in capsys.readouterr().out
    assert "controls=1" in traces._format_trace(traces.read_trace(isolated))
    landscape.cmd_inject(["--task", "description", "--context-policy", "classic",
                          "--no-semantic", "--no-always-skills", "--budget", "1500"])
    assert "quota=791" not in capsys.readouterr().out


@pytest.mark.parametrize("extra", [
    "control=api quota=91 revision=3",
    "control=api quota=91",
    "tenant=elsewhere control=api quota=91 revision=5",
])
def test_no_arbitrary_winner_between_incomparable_notes(isolated, extra):
    seed(notes() + [SCOPE + " " + extra])
    c = select(isolated)
    assert not c["selected"] and c["counts"]["ambiguous"] == 2


def test_never_splice_two_sites():
    p = PromptPolicy("codex", "env=prod controls=api,disk")
    group = [{"entry": {"fact": {"fact_text": f"env=prod site={s} control={k}"}}}
             for k, s in (("api", "red"), ("disk", "blue"))]
    counts = Counter()
    assert not p.shortlist(group, counts)
    assert counts["ambiguous"] == 2


def test_low_priority_new_revision_never_exposes_old_one(isolated, monkeypatch):
    seed([SCOPE + " control=api quota=1 revision=1",
          SCOPE + " control=api quota=4 revision=2 " + "description " * 150])
    monkeypatch.setattr(landscape, "INJECT_MIN_PRIORITY", .01)
    c = select(isolated, query=SCOPE + " control=api")
    assert not c["selected"] and c["counts"]["older_revision"] == 1 and c["counts"]["low_priority"] == 1


def test_unscoped_priority_floor_and_weak_tail_remain_separate(isolated, monkeypatch):
    seed(["output quota", "output quota " + "background " * 40])
    c = select(isolated, query="output quota")
    assert [r["id"] for r in c["selected"]] == [1]
    assert c["counts"]["weak_tail"] == 1
    monkeypatch.setattr(landscape, "INJECT_MIN_PRIORITY", 100)
    c = select(isolated, query="output quota")
    assert c["counts"]["low_priority"] == 2 and not c["selected"]


def test_worker_filter_withholds_remainder_of_group(isolated, monkeypatch):
    monkeypatch.setattr(landscape, "_WORKER_IDENTITY_MARKERS", ("synthetic-marker",))
    rows = notes()
    rows[1] += " synthetic-marker"
    seed(rows)
    landscape.cmd_inject(["--task", QUERY, "--context-policy", "claude", "--profile", "worker",
                          "--no-semantic", "--no-always-skills", "--budget", "1500"])
    c = traces.read_trace(isolated)["corpus"]
    assert c["counts"]["worker_filtered"] == 1
    assert c["counts"]["incomplete"] == 1 and not c["selected"]


def test_session_repeat_counts_toward_completeness_and_invalid_cache_rejected(isolated):
    seed(notes() + [notes()[0]])
    opts = dict(task=QUERY, seen=set(), policy="uncontested", limit=3, budget=1200,
                cap=None, context_policy="codex")
    with closing(facts.init_db()) as db:
        corpus = landscape._corpus_entries(db, None, None)
        selected, counts = landscape._rank_facts(corpus, {}, **opts)
        assert len(selected) == 3
        rows = [dict(id=r["entry"]["fact_id"], **{k: r[k] for k in ("signals", "score", "priority", "tokens")})
                for r in selected]
        reply = dict(rows=rows[:-1], counts=counts, screened=0)
        with pytest.raises(ValueError, match="incomplete"):
            rankd._restore(db, reply, opts)
        opts["seen"].add(landscape._corpus_key(selected[0]["text"]))
        retained, counts = landscape._rank_facts(corpus, {}, **opts)
        assert len(retained) == 2 and counts["session_dedup"] == 1
        assert len(rankd._restore(db, dict(reply, rows=rows[1:], counts=counts), opts)) == 2
