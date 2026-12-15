"""Phase 3 — retrieval-augmented routing (route_suggest). Read-only; grounds + flags unverified."""
import sqlite3

from gaius._core import route_suggest


def _facts_db(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "facts.db"))
    conn.execute(
        "CREATE TABLE facts (id INTEGER PRIMARY KEY, domain TEXT, fact_text TEXT, "
        "confirmation_count INTEGER, score REAL, outcome TEXT, confidence_source TEXT, tombstoned_at TEXT)")
    return conn


def test_route_suggest_grounds_and_flags_unverified(tmp_path):
    conn = _facts_db(tmp_path)
    conn.executemany(
        "INSERT INTO facts (domain,fact_text,confirmation_count,score,outcome,confidence_source,tombstoned_at) "
        "VALUES (?,?,?,?,?,?,?)",
        [
            ("networking", "flannel MTU is 1050", 5, 0.9, None, "agent", None),       # unverified
            ("networking", "headscale is the overlay", 3, 0.8, None, "agent", None),  # unverified
            ("networking", "DNS is technitium", 2, 0.7, "confirmed", "agent", None),  # verified (outcome)
            ("storage", "seaweedfs replaced minio", 4, 0.6, None, "human", None),     # other domain
            ("networking", "tombstoned old fact", 9, 1.0, None, "agent", "2026-01-01"),  # excluded
        ])
    conn.execute("ALTER TABLE facts ADD COLUMN last_verified_at")
    conn.execute("ALTER TABLE facts ADD COLUMN last_verification_result")
    conn.execute("UPDATE facts SET last_verified_at='2025-07-01', last_verification_result='passed' WHERE id=3")
    conn.execute("UPDATE facts SET outcome='confirmed' WHERE id=1")
    conn.commit()

    res = route_suggest(conn, "flannel headscale technitium overlay", hint="networking", max_facts=10)
    assert res["primary_domain"] == "networking"
    texts = [f["text"] for f in res["supporting_facts"]]
    assert any("flannel MTU" in t for t in texts)
    assert all("tombstoned" not in t for t in texts)   # tombstoned excluded
    assert all("seaweedfs" not in t for t in texts)    # other domain excluded
    assert len(res["supporting_facts"]) == 3
    assert res["unverified_supporting"] == 2           # 2 agent/no-outcome; 1 outcome-verified
    verified = [f for f in res["supporting_facts"] if f["verified"]]
    assert len(verified) == 1 and "technitium" in verified[0]["text"]


def test_route_suggest_no_facts_no_crash(tmp_path):
    conn = _facts_db(tmp_path)
    res = route_suggest(conn, "something with no matching facts", hint="storage")
    assert res["primary_domain"] == "storage"
    assert res["supporting_facts"] == []
    assert res["unverified_supporting"] == 0
    assert res["outcome_winrates"] == []  # no task_outcomes table in this fixture


def test_route_suggest_entity_signal_absent_gracefully(tmp_path):
    """Pre-Gap-13 DBs have no fact_entities table — signal degrades to empty."""
    conn = _facts_db(tmp_path)
    res = route_suggest(conn, "couchdb compaction tuning", hint="services")
    assert res["entity_domains"] == []
    assert res["matched_entities"] == []
    assert res["primary_domain"] == "services"


def test_route_suggest_entity_signal_grounds_primary(tmp_path):
    """Entity-grounded KG signal routes tokens the keyword map doesn't know.
    'couchdb' is absent from DOMAIN_KEYWORDS and from the fact TEXTS below —
    only the fact_entities linkage can route it."""
    conn = _facts_db(tmp_path)
    conn.execute("CREATE TABLE fact_entities (fact_id INTEGER, entity_id TEXT, "
                 "PRIMARY KEY (fact_id, entity_id))")
    conn.executemany(
        "INSERT INTO facts (id,domain,fact_text,confirmation_count,score,outcome,confidence_source,tombstoned_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        [
            (1, "services", "obsidian livesync backend deployed", 2, 0.8, None, "agent", None),
            (2, "services", "basic-auth relay for the vault viewer", 1, 0.6, None, "agent", None),
            (3, "storage", "tombstoned entity fact", 1, 0.5, None, "agent", "2026-01-01"),
        ])
    conn.executemany("INSERT INTO fact_entities VALUES (?,?)",
                     [(1, "service:couchdb"), (2, "service:couchdb"), (3, "service:couchdb")])
    conn.commit()

    res = route_suggest(conn, "couchdb compaction is slow")
    assert res["matched_entities"] == ["service:couchdb"]
    assert res["entity_domains"] == [{"domain": "services", "fact_count": 2}]  # tombstoned excluded
    assert res["primary_domain"] == "services"
    # entity-linked facts surface as supporting evidence even though their
    # TEXTS share no substring with the query (LIKE alone would return nothing)
    ids = {f["id"] for f in res["supporting_facts"]}
    assert ids == {1, 2}


def test_all_routes_screen_full_text_and_dont_label_failures_verified(tmp_path):
    conn = _facts_db(tmp_path)
    conn.execute("ALTER TABLE facts ADD COLUMN review_state")
    conn.execute("CREATE TABLE fact_entities (fact_id INTEGER, entity_id TEXT)")
    conn.executemany("INSERT INTO facts VALUES (?, 'storage', ?, 4, ?, ?, 'agent', NULL, ?)", [
        (1, "couchdb excluded", 9, None, "rejected"),
        (2, "couchdb hidden " + "x " * 100 + "xai-" + "A" * 24, 8, None, "auto"),
        (3, "couchdb ignored", 7, "rejected", "auto"),
        (4, "couchdb visible", 6, "error", "auto"),
    ])
    for query in ("couchdb", "zzzzzy"):
        answer = route_suggest(conn, query, hint="storage", max_facts=1)
        assert [r["id"] for r in answer["supporting_facts"]] == [4]
        assert answer["unverified_supporting"] == 1
    conn.executemany("INSERT INTO fact_entities VALUES (?, 'service:couchdb')", [(n,) for n in range(1,5)])
    answer = route_suggest(conn, "couchdb", max_facts=1)
    assert [r["id"] for r in answer["supporting_facts"]] == [4]
