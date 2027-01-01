"""Self-contained domain diagnostics. No live corpus, config or delivery history."""
from contextlib import closing
import json
import os
import sqlite3
import time

import pytest

os.environ["GAIUS_CONFIG"] = os.devnull
from gaius import _core, domain_advice as advice


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(_core, "_gaius_cfg", {})
    path = tmp_path / "facts.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("""CREATE TABLE facts(
            id INTEGER PRIMARY KEY, domain, fact_key, fact_text, sessions,
            review_state DEFAULT 'auto', outcome, tombstoned_at, conflict_with,
            training_excluded, last_verification_result, is_inference, first_seen)""")
    return path, tmp_path / "telemetry.db"


def _words(i):
    return chr(97 + i // 26) + chr(97 + i % 26)


def seed(path, n, domain="general", text="dns resolver cname", origins=6):
    with closing(sqlite3.connect(path)) as db:
        db.executemany("INSERT INTO facts(domain, fact_key, fact_text, sessions) VALUES (?,?,?,?)", [
            (domain, f"unpublished-key-{i}", f"{text} example {_words(i)}",
             json.dumps([f"confidential-session-{i % origins}", f"repeat-{i}"])) for i in range(n)
        ])
        db.commit()


def _group(paths, n=12, origins=6, **kwargs):
    seed(paths[0], n, origins=origins, **kwargs)
    seed(paths[0], 40, domain=kwargs.get("domain", "general"), text="other notes")


def test_branch_routing_and_read_only_reports(paths):
    _group(paths)
    before = paths[0].read_bytes()
    result = advice.domain_advice(*paths)
    assert result["status"] == "ok"
    assert result["branches"] == [dict(action="branch", source="general", theme="dns",
                                       target="dns", facts=12, sessions=6, domain_facts=52,
                                       largest_session_share=.1667, distinct_terms=3)]
    assert result["exposure"]["status"] == "unavailable"
    assert result["rebalance"] == []
    assert paths[0].read_bytes() == before and not paths[1].exists()
    seed(paths[0], 10, domain="networking")
    reroute = advice.domain_advice(*paths)["branches"][0]
    assert reroute["action"] == "route_existing" and reroute["target"] == "networking"
    seed(paths[0], 10, domain="dns")
    assert advice.domain_advice(*paths)["branches"][0]["target"] == "dns"


def test_specific_source_and_bounded_vocabulary(paths):
    _group(paths, domain="networking")
    seed(paths[0], 45, domain="unknown-private-site")
    seed(paths[0], 12, domain="networking", text="https://secret-host.invalid/dns resolver.example.org")
    report = advice.domain_advice(*paths)
    assert report["branches"][0]["source"] == "networking"
    assert report["branches"][0]["facts"] == 12
    assert report["corpus"]["unmapped"] == 45
    output = json.dumps(report)
    for name in ("secret-host", "example.org", "unknown-private-site", "confidential-session",
                 "unpublished-key", "resolver", "cname"):
        assert name not in output


@pytest.mark.parametrize("changes", [
    {"origins": 1}, {"origins": 4}, {"n": 9}, {"text": "dns resolver"},
    {"text": "dns resolver cname backup restore recovery"},
    {"text": "dns resolver cname " + "xai-" + "A" * 24},
])
def test_weak_or_ambiguous_evidence_does_not_split(paths, changes):
    _group(paths, **changes)
    assert advice.domain_advice(*paths)["branches"] == []


@pytest.mark.parametrize("update", [
    "review_state='agent-reviewed'", "review_state='pending'", "outcome='refuted'",
    "outcome='rejected'", "review_state='rejected'", "training_excluded=1",
    "tombstoned_at='2025-01-01'", "conflict_with='2'", "last_verification_result='failed'",
    "is_inference=1", "sessions='malformed'", """sessions='["mcp","real"]'""",
    "fact_text='DNS resolver  cname ' || id",
    "sessions=CASE WHEN id<=6 THEN '[\"dominant\"]' ELSE sessions END",
])
def test_unreliable_or_duplicate_rows_cannot_create_a_theme(paths, update):
    _group(paths)
    with closing(sqlite3.connect(paths[0])) as db:
        db.execute("UPDATE facts SET " + update + " WHERE id<=12")
        db.commit()
    assert advice.domain_advice(*paths)["branches"] == []


def test_small_source_and_no_meaningful_remainder(paths):
    seed(paths[0], 39)
    assert not advice.domain_advice(*paths)["branches"]
    seed(paths[0], 41)
    assert not advice.domain_advice(*paths)["branches"]


def test_aliases_and_extra_terms_are_input_only(paths, monkeypatch):
    _group(paths, domain="private_alias", text="sprocket widget gadget")
    assert not advice.domain_advice(*paths)["branches"]
    monkeypatch.setattr(_core, "_gaius_cfg", {"domain_advice": {
        "aliases": {"private_alias": "general", "another": "unknown-name"},
        "theme_keywords": {"dns": ["sprocket", "widget", "gadget"], "unknown-name": ["widget"]},
    }})
    result = advice.domain_advice(*paths)
    assert result["branches"][0]["theme"] == "dns"
    assert not any(s in json.dumps(result) for s in ("private_alias", "unknown-name", "sprocket"))


def _deliver(paths):
    # Five sessions, four prompts each. Every session receives the same ten
    # storage statements, never the other thirty available networking facts.
    seed(paths[0], 10, "storage", "volume mount disk")
    seed(paths[0], 30, "networking", "tunnel subnet route")
    with closing(sqlite3.connect(paths[1])) as db:
        db.executescript("""
            CREATE TABLE retrieval_traces(prompt_event_id INTEGER PRIMARY KEY, ts, report);
            CREATE TABLE hook_deliveries(prompt_event_id, event, status, session_hash,
                finished_at, clipped, selected_units, inline_units);
        """)
        ts = time.time() - 7200
        for i in range(20):
            report = json.dumps({"selected": [{"id": n} for n in range(1, 11)],
                                 "ignored": "private trace content"})
            db.execute("INSERT INTO retrieval_traces VALUES (?,?,?)", (i, ts, report))
            db.execute("INSERT INTO hook_deliveries VALUES (?, 'UserPromptSubmit','ok',?,?,0,42,42)",
                       (i, f"private-recipient-{i // 4}", ts))
        db.commit()


def test_a_delivered_prompt_counts_as_a_full_prompt():
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE retrieval_traces(prompt_event_id INTEGER PRIMARY KEY, ts, report);
        CREATE TABLE hook_deliveries(prompt_event_id, event, status, session_hash,
            finished_at, clipped, selected_units, inline_units);
    """)
    now = time.time()
    db.execute("""INSERT INTO hook_deliveries VALUES
                  (1, 'UserPromptSubmit', 'delivered', 'session', ?, 0, 10, 10)""",
               (now - 10,))
    summary, pending = advice._exposure(db, 24, {}, {})
    assert summary["full_prompts"] == 1
    assert pending == []
    db.execute("UPDATE hook_deliveries SET status='prepared'")
    summary, _pending = advice._exposure(db, 24, {}, {})
    assert summary["full_prompts"] == 0


def test_rebalance_is_session_balanced_emission_evidence(paths):
    _deliver(paths)
    before = [p.read_bytes() for p in paths]
    report = advice.domain_advice(*paths)
    assert report["exposure"]["status"] == "ok"
    assert report["exposure"]["linked_prompts"] == 20
    assert report["exposure"]["mapped_slots"] == 200
    assert report["exposure"]["unique_session_facts"] == 50
    small, large = report["rebalance"]
    assert small["domain"] == "networking" and small["direction"] == "underrepresented"
    assert small["corpus_share"] == .75 and small["emission_share"] == 0
    assert large["domain"] == "storage" and large["direction"] == "overrepresented"
    assert large["recipient_sessions"] == 5 and large["ratio"] == 4
    assert "private" not in json.dumps(report)
    assert advice.domain_advice(*paths, hours=1)["rebalance"] == []
    assert [p.read_bytes() for p in paths] == before


@pytest.mark.parametrize("change", [
    "UPDATE hook_deliveries SET clipped=1", "UPDATE hook_deliveries SET status='timeout'",
    "UPDATE hook_deliveries SET inline_units=5", "UPDATE hook_deliveries SET event='SessionStart'",
    "UPDATE hook_deliveries SET prompt_event_id=NULL", "UPDATE hook_deliveries SET session_hash=NULL",
    "UPDATE hook_deliveries SET session_hash='one'", "UPDATE retrieval_traces SET report='broken'",
    "INSERT INTO hook_deliveries SELECT * FROM hook_deliveries",
    "INSERT INTO hook_deliveries SELECT NULL,event,status,session_hash,finished_at,clipped,"
    "selected_units,inline_units FROM hook_deliveries",
    "DROP TABLE hook_deliveries",
])
def test_selection_partial_or_incomplete_evidence_never_rebalances(paths, change):
    _deliver(paths)
    with closing(sqlite3.connect(paths[1])) as db:
        db.execute(change)
        db.commit()
    report = advice.domain_advice(*paths)
    assert report["rebalance"] == []
    assert report["exposure"]["status"] != "ok"


def test_cli_handles_missing_and_legacy_without_writes(paths, monkeypatch, capsys):
    from gaius import telemetry
    absent = paths[0].with_name("absent.db")
    monkeypatch.setattr(_core, "DB_PATH", absent)
    monkeypatch.setattr(telemetry, "_DB_PATH", paths[1])
    advice.cmd_domains(["--json"])
    assert json.loads(capsys.readouterr().out)["status"] == "facts_unavailable"
    assert not absent.exists()
    monkeypatch.setattr(_core, "DB_PATH", paths[0])
    with closing(sqlite3.connect(paths[0])) as db:
        db.execute("ALTER TABLE facts DROP COLUMN sessions")
    advice.cmd_domains([])
    assert "No theme" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        advice.cmd_domains(["--hours", "0"])


def test_balanced_sessions_and_zero_coverage_do_not_trigger_advice(paths):
    _deliver(paths)
    with closing(sqlite3.connect(paths[1])) as db:
        # Every session sees 3 storage + 9 networking statements, exactly
        # matching the eligible corpus mix. Repeat the same fact many times.
        selected = [1] * 20 + [2, 3] + list(range(11, 20))
        db.execute("UPDATE retrieval_traces SET report=?",
                   (json.dumps({"selected": [{"id": i} for i in selected]}),))
        db.commit()
    balanced = advice.domain_advice(*paths)
    assert balanced["exposure"]["status"] == "ok"
    assert balanced["exposure"]["unique_session_facts"] == 60
    assert balanced["rebalance"] == []
    with closing(sqlite3.connect(paths[0])) as db:
        db.execute("UPDATE facts SET first_seen='2999-01-01'")
        db.commit()
    assert advice.domain_advice(*paths)["exposure"]["mapped_slots"] == 0


def test_registered_domains_cli_does_not_init_corpus(paths, monkeypatch, capsys):
    from gaius import telemetry
    import sys
    _group(paths)
    monkeypatch.setattr(_core, "DB_PATH", paths[0])
    monkeypatch.setattr(telemetry, "_DB_PATH", paths[1])
    monkeypatch.setattr(_core, "init_db", lambda: pytest.fail("migration attempted"))
    monkeypatch.setattr(sys, "argv", ["gaius", "domains", "--json", "--hours", "48"])
    _core.main()
    result = json.loads(capsys.readouterr().out)
    assert result["hours"] == 48 and result["branches"][0]["theme"] == "dns"
    assert result["rebalance"] == [] and not paths[1].exists()
