"""Exercise promotion, dated review and the production ranking boundaries."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from gaius import _core, facts, landscape, maturity, review
from gaius.evidence import (
    cross_agent_support, evidence_label, evidence_summary, freshness_factor,
    review_weight, support_counts,
)

NOW = datetime(2026, 12, 15, tzinfo=timezone.utc)
OLD = (NOW - timedelta(days=180)).isoformat()


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(facts, "HAS_SQLITE_VEC", False)
    conn = facts.init_db()
    yield conn
    conn.close()


def _add(db, session="s1", agent="reader", family="family1"):
    facts.upsert_fact(db, "ops", "example", "widget queue retention policy",
                      agent, session, "automated", model_family=family)


def _row(db):
    return db.execute("SELECT * FROM facts WHERE fact_key='example'").fetchone()


def _tty(monkeypatch):
    for var in review._AGENT_ENV:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(review.sys.stdin, "isatty", lambda: True)


def test_replay_cannot_manufacture_evidence(db):
    _add(db)
    before = dict(_row(db))
    _add(db, agent="other", family="family2")
    assert dict(_row(db)) == before
    _add(db, session="s2", agent="other", family="family2")
    row = _row(db)
    assert row["confirmation_count"] == 2
    assert support_counts(row) == (2, True)
    assert cross_agent_support(row)
    e = evidence_summary(row)
    assert e["sessions"] == e["agents"] == e["model_families"] == 2
    assert e["verification"] == "unverified"
    assert not e["human_reviewed"]  # legacy source defaults to 'human'
    assert row["human_reviewed_at"] is None and row["last_verified_at"] is None


def test_stale_sightings_do_not_reset_the_clock():
    repeated = dict(first_seen=OLD, last_seen=NOW.isoformat(), confirmation_count=999)
    assert freshness_factor(repeated, NOW) == pytest.approx(0.25)
    assert freshness_factor(dict(repeated, fact_type="live"), NOW) == pytest.approx(1 / 64)
    assert freshness_factor(dict(repeated, fact_type="structural"), NOW) == 1
    assert freshness_factor(dict(repeated, fact_type="procedure"), NOW) == 1
    assert freshness_factor(dict(repeated, fact_type="procedure", is_inference=1), NOW) == pytest.approx(1 / 64)
    assert freshness_factor(dict(repeated, provenance="procedure", fact_type="live"), NOW) == pytest.approx(1 / 64)
    checked = dict(repeated, last_verified_at=NOW.isoformat(), last_verification_result="pass")
    assert freshness_factor(checked, NOW) == 1
    assert freshness_factor(dict(checked, last_verification_result="failed"), NOW) == pytest.approx(0.25)
    assert freshness_factor(dict(checked, last_verified_at="2999-01-01"), NOW) == pytest.approx(0.25)
    assert freshness_factor(dict(checked, last_verified_at="invalid"), NOW) == pytest.approx(0.25)


def test_legacy_or_malformed_metadata_does_not_disclose_arbitrary_values():
    fact = dict(last_seen=OLD, source="human", sessions='["s1", "s1", null, "unknown"]',
                agents="bad input", model_families='{"bad":1}', review_state="bad input",
                last_verification_result="bad input", human_reviewed_at=NOW.isoformat())
    assert support_counts(fact) == (1, False)
    assert freshness_factor(fact, NOW) == pytest.approx(0.25)
    assert not cross_agent_support(fact)
    assert "bad" not in evidence_label(fact)
    assert "s1" not in evidence_label(fact)
    assert evidence_summary({})["age_days"] is None
    assert 0 < freshness_factor({}) < 1


def test_review_and_conflict_override_diversity():
    fact = dict(sessions='["a","b"]', agents='["x","y"]', model_families='["one","two"]')
    assert cross_agent_support(fact)
    assert not cross_agent_support(dict(fact, sessions='["a","a"]'))
    for update in ({"review_state": "pending"}, {"review_state": "agent-reviewed"},
                   {"conflict_with": "123"}, {"confidence_source": "contradiction"},
                   {"last_verification_result": "failed"}):
        row = dict(fact, **update)
        assert review_weight(row) == 0.6
        assert not cross_agent_support(row)
        assert support_counts(row) == (1, False)
    assert review_weight(dict(fact, review_state="rejected")) == 0
    assert review_weight(dict(fact, outcome="rejected")) == 0


def test_confirm_distinguishes_approval_from_check(db, monkeypatch):
    _add(db)
    old = (datetime.now(timezone.utc) - timedelta(days=180)).isoformat()
    db.execute("UPDATE facts SET first_seen=?, fact_type='live'", (old,))
    db.commit()
    fid = str(_row(db)["id"])
    _tty(monkeypatch)
    review.cmd_confirm([fid])
    row = _row(db)
    assert row["human_reviewed_at"] and row["last_verified_at"] is None
    assert evidence_summary(row)["human_reviewed"]
    assert freshness_factor(row) < .02
    review.cmd_confirm([fid, "--checked"])
    row = _row(db)
    assert evidence_summary(row)["verification"] == "human-checked"
    assert freshness_factor(row) > .99
    assert row["confirmation_count"] == 1


def test_agent_cannot_attest_independent_check(db, monkeypatch):
    _add(db)
    _tty(monkeypatch)
    monkeypatch.setenv("CODEX_THREAD_ID", "test")
    with pytest.raises(SystemExit) as err:
        review.cmd_confirm([str(_row(db)["id"]), "--checked"])
    assert err.value.code == 2
    assert not _row(db)["last_verified_at"] and not _row(db)["human_reviewed_at"]


def test_quiz_yes_is_an_endorsement_only(db, monkeypatch):
    _add(db)
    _tty(monkeypatch)
    monkeypatch.setattr("builtins.input", lambda _: "y")
    review.cmd_quiz(["--budget", "1"])
    row = _row(db)
    assert row["human_reviewed_at"] and not row["last_verified_at"]
    assert row["confirmation_count"] == 1


def test_readiness_excludes_ineligible_rows_and_uses_supported_sources(db, capsys):
    _add(db)
    db.executemany("INSERT INTO facts (domain, fact_key, fact_text, review_state, "
                   "training_excluded, tombstoned_at) VALUES ('ops', ?, 'other', ?, ?, ?)",
                   [("retired", "auto", 0, OLD), ("rejected", "rejected", 0, None),
                    ("excluded", "auto", 1, None)])
    db.execute("UPDATE facts SET confirmation_count=1000")
    db.commit()
    rows = maturity._maturity_rows(db)
    assert len(rows) == 1
    assert maturity._maturity_score(rows * 20) < 1
    maturity.cmd_snapshot([])
    result = json.loads(capsys.readouterr().out)
    assert result["total_facts"] == 1
    assert next(d for d in result["domains"] if d["domain"] == "ops")["avg_confirmation"] == 1


def test_legacy_db_migrates_without_assigning_review_history(db):
    _add(db)
    db.execute("ALTER TABLE facts DROP COLUMN human_reviewed_at")
    db.commit()
    upgraded = facts.init_db()
    try:
        assert _row(upgraded)["human_reviewed_at"] is None
    finally:
        upgraded.close()


def test_real_injection_ranks_verified_before_recently_repeated(db, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(landscape, "MEMORY_DIR", tmp_path / "empty")
    monkeypatch.setenv("GAIUS_HANDOFF_DIR", str(tmp_path / "empty"))
    monkeypatch.setattr(landscape, "load_domain_stats", lambda: {})
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=120)).isoformat()
    # Include unrelated documents for meaningful inverse document frequency.
    db.executemany("INSERT INTO facts (fact_key, domain, fact_text) VALUES (?, 'ops', 'unrelated corpus sample')",
                   [(f"filler{i}",) for i in range(30)])
    # Equal-length rows, identical query terms. Give the stale row the insertion
    # order advantage and many repetitions. Only one row has dated evidence.
    for key, checked in [("older", None), ("newer", now.isoformat())]:
        db.execute(
            "INSERT INTO facts (fact_key, domain, fact_text, first_seen, last_seen, score, "
            "confirmation_count, last_verified_at, last_verification_result) "
            "VALUES (?, 'ops', ?, ?, ?, 1.0, ?, ?, ?)",
            (key, f"widget shard retention pressure {key}", old, now.isoformat(),
             1 if checked else 900, checked, "pass" if checked else None))
    db.commit()
    landscape.cmd_inject(["--budget", "2500", "--no-semantic", "--no-always-skills",
                          "--task", "widget shard retention pressure", "--format", "plain"])
    output = capsys.readouterr().out
    assert "pressure newer" in output
    assert "pressure older" not in output or output.index("pressure newer") < output.index("pressure older")
    assert "checked=0d" in output


def test_synthetic_session_ids_are_never_corroboration(db):
    _add(db, "mcp")
    for session in ("MCP", "http", "mcp-session", "session", "ansible", "aliases", "reconcile", ""):
        _add(db, session, "other", "family2")
    assert evidence_summary(_row(db))["sessions"] == 0
    assert _row(db)["confirmation_count"] == 1
    _add(db, "real")
    _add(db, " REAL ", "other", "family2")
    row = _row(db)
    assert row["confirmation_count"] == 1
    assert support_counts(row) == (1, False)
    assert not cross_agent_support(row)
    assert evidence_summary(row)["sessions"] == 1


def test_bad_provenance_does_not_block_ingest_or_rewrite_history(db):
    _add(db)
    db.execute("UPDATE facts SET agents='broken'")
    db.commit()
    _add(db, "s2")
    assert _row(db)["agents"] == "broken"
    assert _row(db)["confirmation_count"] == 1
    assert not db.in_transaction


def test_conflicting_claim_keeps_its_own_evidence_until_human_settles(db, monkeypatch):
    original = "weekly snapshot jobs run on the staging search cluster"
    opposite = "weekly snapshot jobs do not run on the staging search cluster"
    assert not facts._compatible_claims(original, opposite)
    assert not facts._compatible_claims(original + " port 8080", original + " port 8081")
    for key, text in [("example", original), ("challenger", opposite)]:
        facts.upsert_fact(db, "ops", key, text, "reader", key, "automated")
    first = _row(db)
    other = db.execute("SELECT * FROM facts WHERE fact_key='challenger'").fetchone()
    assert first["review_state"] == other["review_state"] == "pending"
    assert first["conflict_with"] == str(other["id"])
    _tty(monkeypatch)
    review.cmd_confirm([str(first["id"]), "--checked"])
    assert review_weight(_row(db)) == .6
    review.cmd_reject([str(other["id"])])
    assert review_weight(_row(db)) == 1
    assert not evidence_summary(_row(db))["conflict"]


@pytest.mark.parametrize("command", [review.cmd_defer, review.cmd_agent_review])
@pytest.mark.parametrize("state", ["confirmed", "rejected"])
def test_automated_review_cannot_undo_a_verdict(db, state, command):
    _add(db)
    db.execute("UPDATE facts SET review_state=?", (state,))
    db.commit()
    with pytest.raises(SystemExit):
        command([str(_row(db)["id"])])
    assert _row(db)["review_state"] == state


def test_check_protects_live_fact_from_opt_in_retirement(db, monkeypatch):
    _add(db)
    old = (datetime.now(timezone.utc) - timedelta(days=180)).isoformat()
    db.execute("UPDATE facts SET first_seen=?, last_seen=?, fact_type='live'", (old, old))
    db.commit()
    _tty(monkeypatch)
    review.cmd_confirm([str(_row(db)["id"]), "--checked"])
    maturity.cmd_decay(["--live-ttl-days", "30"])
    assert _row(db)["tombstoned_at"] is None


@pytest.mark.parametrize("verdict", ["confirmed", "rejected"])
def test_upgrade_preserves_newer_human_verdict_and_no_repeat_boost(db, verdict):
    _add(db)
    db.execute("DROP INDEX uq_facts_live_key")
    db.execute("INSERT INTO facts (domain, fact_key, fact_text, review_state, confidence_source, "
               "sessions, confirmation_count) SELECT 'other', fact_key, fact_text, ?, 'human', "
               "sessions, 1 FROM facts WHERE fact_key='example'", (verdict,))
    db.commit()
    upgraded = facts.init_db()
    try:
        kept = upgraded.execute("SELECT * FROM facts WHERE tombstoned_at IS NULL").fetchone()
        assert kept["review_state"] == verdict
        assert kept["confidence_source"] == "human"
        assert kept["confirmation_count"] == 1
        assert evidence_summary(kept)["sessions"] == 1
        assert upgraded.execute("SELECT COUNT(*) FROM facts").fetchone()[0] == 2
        assert upgraded.execute("SELECT COUNT(*) FROM facts WHERE tombstoned_at IS NOT NULL "
                                "AND tombstone_reason IS NOT NULL").fetchone()[0] == 1
    finally:
        upgraded.close()


def test_review_does_not_redate_earlier_independent_check():
    fact = {"review_state": "confirmed", "confidence_source": "human", "fact_type": "procedure",
            "first_seen": OLD, "human_reviewed_at": NOW.isoformat(), "last_verified_at": OLD,
            "last_verification_result": "pass", "is_inference": 1}
    summary = evidence_summary(fact, NOW)
    assert summary["age_days"] == 0
    assert summary["verification_age_days"] == 180
    assert "procedure inferred review=human passed(180d) reviewed=0d" in evidence_label(fact, NOW)
    assert evidence_summary(dict(fact, last_verified_at="2000-01-01"), NOW)["verification"] == "unverified"


def test_distinct_sessions_cannot_offset_age_or_infer_human_proof(db):
    _add(db)
    old = (datetime.now(timezone.utc) - timedelta(days=180)).isoformat()
    db.execute("UPDATE facts SET first_seen=?, last_seen=?, sessions=?, fact_type='procedure', "
               "is_inference=1, outcome='confirmed'", (old, old, json.dumps([f"s{i}" for i in range(100)])))
    row = _row(db)
    assert maturity._maturity_score([row] * 20) < .1
    assert evidence_summary(row)["verification"] == "unverified"
    assert not evidence_summary(row)["human_reviewed"]


def test_governor_matches_literal_names_and_only_active_rows(db, capsys):
    _add(db)
    db.execute("UPDATE facts SET principals=?", (json.dumps(["o'hara", "b"]),))
    db.execute("INSERT INTO facts (domain, fact_key, fact_text, principals, review_state) "
               "SELECT 'other', 'rejected', 'hidden', principals, 'rejected' FROM facts")
    db.commit()
    args = ["--state", "both-confirm", "--principal-b", "b", "--principal-a"]
    maturity.cmd_governor(args + ["o'hara"])
    output = capsys.readouterr().out
    assert "widget queue retention" in output and "hidden" not in output
    maturity.cmd_governor(args + ["%"])
    assert "widget queue retention" not in capsys.readouterr().out


def test_record_without_offline_model(db, monkeypatch, capsys):
    def offline(_):
        raise OSError("private diagnostic")

    monkeypatch.setattr(facts, "HAS_SQLITE_VEC", True)
    monkeypatch.setattr(facts, "_embed_text", offline)
    monkeypatch.setattr(facts, "_SEM_DEDUP_WARNED", False)
    _add(db)
    assert _row(db)["confirmation_count"] == 1
    warning = capsys.readouterr().err
    assert "dedup unavailable" in warning and "private diagnostic" not in warning
