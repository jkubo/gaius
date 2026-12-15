"""Gap-13 KG rebuild — entity extraction expansion, weighted co-occurrence,
fact_entities membership, incremental indexing, export-links, and export-graph."""
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

import pytest

os.environ["GAIUS_CONFIG"] = "/dev/null"
_REPO = Path(__file__).parent.parent
sys.path.insert(0, str(_REPO))

import gaius._core as _gaius_mod
from gaius._core import init_db, upsert_fact
import gaius.kg as kg
from gaius.kg import (
    extract_entities,
    extract_relations,
    kg_index_fact,
    refresh_entity_domains,
    add_triple,
    add_cooccurrence,
    upsert_entity,
    cmd_kg_export_links,
    entity_expand_facts,
    invalidate_triple,
    _MAX_COOCCUR_ENTITIES,
    LLM_EXTRACT_SOURCE,
    llm_extract_index_fact,
)


@pytest.fixture(autouse=True)
def _isolate_db(tmp_path, monkeypatch):
    """Never touch the live DB."""
    monkeypatch.setattr(_gaius_mod, "DB_PATH", tmp_path / "isolated.db")


@pytest.fixture
def conn(tmp_path):
    c = init_db(tmp_path / "facts.db")
    yield c
    c.close()


def _insert_fact(conn, fact_id, text, domain="general"):
    conn.execute(
        "INSERT INTO facts (id, domain, fact_key, fact_text, first_seen, last_seen) "
        "VALUES (?, ?, ?, ?, datetime('now'), datetime('now'))",
        (fact_id, domain, f"key-{fact_id}", text))


# ── Extraction ───────────────────────────────────────────────────────────────

class TestExtraction:
    def test_cve_extraction(self):
        ents = extract_entities("DirtyClone CVE-2026-43503 affects the page cache")
        assert ("cve:cve-2026-43503", "cve-2026-43503", "cve") in ents

    def test_model_extraction(self):
        ents = extract_entities("the scanner runs gemma4-31b on the edge box")
        assert any(e[2] == "model" and e[1] == "gemma4-31b" for e in ents)
        # bare-number version segments must not break the chain (llama-3-70b)
        ents = extract_entities("benchmarked llama-3-70b and qwen2-72b today")
        names = {e[1] for e in ents if e[2] == "model"}
        assert {"llama-3-70b", "qwen2-72b"} <= names

    def test_expanded_services(self):
        ents = extract_entities("seaweedfs filer OOMed; clickhouse ingest and drbd held")
        names = {e[1] for e in ents if e[2] == "service"}
        assert {"seaweedfs", "clickhouse", "drbd"} <= names

    def test_namespace_requires_context_anchor(self):
        # anchored forms extract
        ents = extract_entities("pods in namespace seaweedfs crashed")
        assert ("namespace:seaweedfs", "seaweedfs", "namespace") in ents
        ents = extract_entities("kubectl get pods -n networking | grep flannel")
        assert any(e[0] == "namespace:networking" for e in ents)
        ents = extract_entities("apply with --namespace piraeus-datastore today")
        assert any(e[0] == "namespace:piraeus-datastore" for e in ents)
        # the colon form is deliberately NOT an anchor — it caught Tetragon
        # Linux-ns selectors ("namespace: Pid") and YAML listings on the corpus
        ents = extract_entities("selector has namespace: pid, operator: NotIn")
        assert not [e for e in ents if e[2] == "namespace"]
        # bare common words do NOT extract (the old pattern's false-positive flood)
        ents = extract_entities("the default configuration provides security by default")
        assert not [e for e in ents if e[2] == "namespace"]

    def test_namespace_prose_forms_do_not_extract(self):
        # post-"namespace" verbs and pre-"namespace" adjectives were the
        # measured junk classes on the live corpus — must stay unmatched
        for prose in ["delete this namespace now",
                      "the namespace holds the pods",
                      "moved into the shared namespace yesterday",
                      "namespace verified after the rollout"]:
            ents = extract_entities(prose)
            assert not [e for e in ents if e[2] == "namespace"], prose

    def test_namespace_short_flag_requires_k8s_cli_context(self):
        # every unix tool has a -n flag — without a k8s CLI word on the line
        # these were extracting shell noise (grep -n, sort -n, curl -n)
        for prose in ["grep -n pattern file.txt",
                      "sort -n sizes.txt | head",
                      "curl -n netrc-endpoint"]:
            ents = extract_entities(prose)
            assert not [e for e in ents if e[2] == "namespace"], prose
        ents = extract_entities("helm upgrade seaweedfs -n seaweedfs-ns ./chart")
        assert any(e[0] == "namespace:seaweedfs-ns" for e in ents)

    def test_node_pattern_unchanged(self):
        ents = extract_entities("k8s-r1-web-gpu-01 rebooted")
        assert any(e[2] == "node" for e in ents)

    def test_high_frequency_prose_incidents_removed(self):
        ents = extract_entities("request timeout and degraded performance")
        assert not [e for e in ents if e[2] == "incident"]

    def test_aliases_canonicalize(self):
        # builtin morphology aliases: postgres→postgresql, oomkilled→oomkill
        ents = extract_entities("postgres pod was oomkilled again")
        ids = {e[0] for e in ents}
        assert "service:postgresql" in ids and "service:postgres" not in ids
        assert "incident:oomkill" in ids and "incident:oomkilled" not in ids
        # alias target dedups with a direct mention of the canonical form
        ents = extract_entities("postgres and postgresql are the same thing")
        assert len([e for e in ents if e[2] == "service"]) == 1

    def test_compound_product_names_excluded(self):
        ents = extract_entities("Grafana Alloy DaemonSet ships logs to Docker Hub")
        names = {e[1] for e in ents if e[2] == "service"}
        assert "grafana" not in names   # "Grafana Alloy" is Alloy, not the dashboard
        assert "docker" not in names    # "Docker Hub" is a registry, not the runtime
        assert "alloy" in names
        ents = extract_entities("grafana dashboard broke and docker restarted")
        names = {e[1] for e in ents if e[2] == "service"}
        assert {"grafana", "docker"} <= names

    def test_model_pattern_excludes_pvc_names(self):
        ents = extract_entities("pvc-273b went StandAlone on drbd")
        assert not [e for e in ents if e[2] == "model"]


# ── Indexing: fact_entities, weights, typed pairs, watermark ─────────────────

class TestKgIndexFact:
    def test_fact_entities_and_watermark(self, conn):
        _insert_fact(conn, 1, "seaweedfs uses drbd volumes", "storage")
        kg_index_fact(conn, 1, "seaweedfs uses drbd volumes", "storage")
        conn.commit()
        fe = conn.execute("SELECT entity_id FROM fact_entities WHERE fact_id = 1").fetchall()
        assert {r[0] for r in fe} >= {"service:seaweedfs", "service:drbd"}
        stamped = conn.execute("SELECT kg_indexed_at FROM facts WHERE id = 1").fetchone()[0]
        assert stamped is not None

    def test_cooccurrence_weight_aggregates(self, conn):
        for fid, text in [(1, "drbd and linstor quorum"), (2, "linstor drives drbd replication")]:
            _insert_fact(conn, fid, text, "storage")
            kg_index_fact(conn, fid, text, "storage")
        conn.commit()
        rows = conn.execute(
            "SELECT subject, object, weight FROM triples WHERE predicate = 'co_occurs_with'").fetchall()
        assert len(rows) == 1  # one aggregated edge, not one per fact
        subj, obj, weight = rows[0]
        assert weight == 2
        assert subj < obj  # canonical symmetric order

    def test_cooccurrence_predicates_stay_weak(self, conn):
        # Co-occurrence must never assert strong semantics (affected_by etc.) —
        # a Splunk-CVE fact would otherwise brand postgresql as affected. Cross-
        # type pairs get symmetric mentioned_with with sorted subject.
        text = "k8s-r1-web-gpu-01 vulnerable to CVE-2026-43503"
        _insert_fact(conn, 1, text, "security")
        kg_index_fact(conn, 1, text, "security")
        row = conn.execute("SELECT subject, predicate, object FROM triples").fetchone()
        assert row[1] == "mentioned_with"
        assert row[0] == "cve:cve-2026-43503"       # sorted: c < n
        assert row[2] == "node:k8s-r1-web-gpu-01"
        strong = conn.execute(
            "SELECT COUNT(*) FROM triples WHERE predicate IN "
            "('affected_by','has_storage','runs_model')").fetchone()[0]
        assert strong == 0

    def test_cooccurrence_respects_proximity_window(self, conn):
        text = "drbd quorum flapped this morning." + (" filler" * 60) + " unrelated linstor footnote"
        _insert_fact(conn, 1, text, "storage")
        kg_index_fact(conn, 1, text, "storage")
        assert conn.execute("SELECT COUNT(*) FROM triples").fetchone()[0] == 0
        # both entities still get fact membership rows
        fe = {r[0] for r in conn.execute("SELECT entity_id FROM fact_entities").fetchall()}
        assert {"service:drbd", "service:linstor"} <= fe

    def test_relation_derived_entities_get_fact_links(self, conn):
        text = "cctv-api runs on k8s-r1-web-gpu-02 now"
        _insert_fact(conn, 1, text, "services")
        kg_index_fact(conn, 1, text, "services")
        row = conn.execute(
            "SELECT subject, predicate, object FROM triples WHERE predicate = 'runs_on'").fetchone()
        assert row is not None
        fe = {r[0] for r in conn.execute("SELECT entity_id FROM fact_entities").fetchall()}
        assert row[0] in fe and row[2] in fe  # invariant: every entity reachable from a fact

    def test_pair_cap_reports_skipped(self, conn, monkeypatch):
        many = "traefik nginx grafana prometheus loki mimir redis etcd flannel kafka"
        _insert_fact(conn, 1, many, "services")
        skipped = kg_index_fact(conn, 1, many, "services")
        assert skipped == 10 - _MAX_COOCCUR_ENTITIES
        n_pairs = conn.execute(
            "SELECT COUNT(*) FROM triples WHERE predicate = 'co_occurs_with'").fetchone()[0]
        assert n_pairs == _MAX_COOCCUR_ENTITIES * (_MAX_COOCCUR_ENTITIES - 1) // 2

    def test_excluded_types_get_no_edges_but_keep_membership(self, conn, monkeypatch):
        import re as _re
        monkeypatch.setattr(kg, "_ENTITY_PATTERNS", {
            "agent": _re.compile(r"\bnova\b", _re.I),
            "service": _re.compile(r"\bdrbd\b", _re.I),
        })
        _insert_fact(conn, 1, "nova fixed drbd", "storage")
        kg_index_fact(conn, 1, "nova fixed drbd", "storage")
        assert conn.execute("SELECT COUNT(*) FROM triples").fetchone()[0] == 0
        fe = {r[0] for r in conn.execute("SELECT entity_id FROM fact_entities").fetchall()}
        assert "agent:nova" in fe and "service:drbd" in fe

    def test_refresh_entity_domains_majority_vote(self, conn):
        for fid, domain in [(1, "storage"), (2, "storage"), (3, "general")]:
            text = "drbd resource stuck"
            _insert_fact(conn, fid, text, domain)
            kg_index_fact(conn, fid, text, domain)
        refresh_entity_domains(conn)
        conn.commit()
        dom = conn.execute("SELECT domain FROM entities WHERE id = 'service:drbd'").fetchone()[0]
        assert dom == "storage"

    def test_upsert_fact_auto_indexes_kg(self, conn):
        upsert_fact(conn, "storage", "auto-kg-1", "seaweedfs volume on drbd failed",
                    agent="test", session_uuid="s1", provenance="test")
        fe = conn.execute("SELECT COUNT(*) FROM fact_entities").fetchone()[0]
        assert fe >= 2  # KG stays current at insert time, no manual index needed


# ── Incremental index (watermark makes weight aggregation idempotent) ────────

class TestIncrementalIndex:
    def test_second_index_run_adds_nothing(self, conn, monkeypatch, tmp_path):
        monkeypatch.setattr(_gaius_mod, "DB_PATH", tmp_path / "facts.db")
        _insert_fact(conn, 1, "drbd and linstor quorum", "storage")
        conn.commit()
        kg.cmd_kg(["index"])
        w1 = sqlite3.connect(str(tmp_path / "facts.db")).execute(
            "SELECT COALESCE(SUM(weight),0) FROM triples").fetchone()[0]
        kg.cmd_kg(["index"])  # same facts again — watermark must skip them
        w2 = sqlite3.connect(str(tmp_path / "facts.db")).execute(
            "SELECT COALESCE(SUM(weight),0) FROM triples").fetchone()[0]
        assert w1 == w2 > 0


# ── --help on hand-parsed subcommands must answer, never execute ─────────────
#
# Regression for the 2026-09-04 finding: `gaius kg index --help` ran the
# indexer, and `gaius kg index --rebuild --help` would have wiped the graph
# before "helping". The guard lives at the dispatch seam in cmd_kg; these tests
# pin that every hand-parsed subcommand honours -h/--help without touching data.

class TestSubcommandHelpGuard:
    def _seed_and_index(self, conn, monkeypatch, tmp_path):
        monkeypatch.setattr(_gaius_mod, "DB_PATH", tmp_path / "facts.db")
        _insert_fact(conn, 1, "drbd and linstor quorum", "storage")
        conn.commit()
        kg.cmd_kg(["index"])
        return sqlite3.connect(str(tmp_path / "facts.db"))

    def _counts(self, db):
        return tuple(db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                     for t in ("entities", "triples", "fact_entities"))

    def test_index_rebuild_help_does_not_wipe(self, conn, monkeypatch, tmp_path, capsys):
        db = self._seed_and_index(conn, monkeypatch, tmp_path)
        before = self._counts(db)
        assert before[0] > 0 and before[2] > 0
        capsys.readouterr()
        kg.cmd_kg(["index", "--rebuild", "--help"])
        out = capsys.readouterr().out
        assert out.startswith("Usage: gaius kg index")
        assert "Rebuilding" not in out and "Indexing" not in out
        assert self._counts(db) == before
        # the watermark must be untouched too: nothing was reset to NULL
        assert db.execute(
            "SELECT COUNT(*) FROM facts WHERE kg_indexed_at IS NULL").fetchone()[0] == 0

    def test_index_help_does_not_index(self, conn, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(_gaius_mod, "DB_PATH", tmp_path / "facts.db")
        _insert_fact(conn, 1, "drbd and linstor quorum", "storage")
        conn.commit()
        capsys.readouterr()
        kg.cmd_kg(["index", "--help"])
        out = capsys.readouterr().out
        assert out.startswith("Usage: gaius kg index")
        db = sqlite3.connect(str(tmp_path / "facts.db"))
        assert db.execute("SELECT COUNT(*) FROM entities").fetchone()[0] == 0
        assert db.execute(
            "SELECT COUNT(*) FROM facts WHERE kg_indexed_at IS NULL").fetchone()[0] == 1

    @pytest.mark.parametrize("flag", ["-h", "--help"])
    @pytest.mark.parametrize("subcmd", ["stats", "query", "timeline", "invalidate"])
    def test_every_hand_parsed_subcommand_answers_help(self, subcmd, flag, monkeypatch,
                                                       tmp_path, capsys):
        monkeypatch.setattr(_gaius_mod, "DB_PATH", tmp_path / "facts.db")
        capsys.readouterr()
        kg.cmd_kg([subcmd, flag])
        out = capsys.readouterr().out
        assert out.startswith(f"Usage: gaius kg {subcmd}")
        # query/timeline must not have searched for an entity literally named "--help"
        assert "No entities matching" not in out
        assert "Knowledge Graph Statistics" not in out

    def test_help_after_positional_args_still_answers(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(_gaius_mod, "DB_PATH", tmp_path / "facts.db")
        capsys.readouterr()
        kg.cmd_kg(["invalidate", "a", "b", "--help"])
        assert capsys.readouterr().out.startswith("Usage: gaius kg invalidate")

    def test_unknown_subcommand_help_lists_available(self, monkeypatch, tmp_path, capsys):
        monkeypatch.setattr(_gaius_mod, "DB_PATH", tmp_path / "facts.db")
        capsys.readouterr()
        kg.cmd_kg(["bogus", "--help"])
        out = capsys.readouterr().out
        assert "Unknown kg subcommand: bogus" in out and "Available:" in out


# ── add_triple supersession (open (s,p) with a different object) ─────────────

class TestAddTripleSupersession:
    def test_add_triple_invalidates_prior_open_triple(self, conn):
        add_triple(conn, "service:cctv-api", "runs_on", "node:k8s-r1-web-gpu-01",
                   valid_from="2026-01-01T00:00:00Z")
        add_triple(conn, "service:cctv-api", "runs_on", "node:k8s-r1-web-gpu-02",
                   valid_from="2026-02-01T00:00:00Z")
        rows = conn.execute(
            "SELECT object, valid_from, valid_to FROM triples "
            "WHERE subject = ? AND predicate = ? ORDER BY valid_from",
            ("service:cctv-api", "runs_on"),
        ).fetchall()
        assert len(rows) == 2
        open_rows = [r for r in rows if r["valid_to"] is None]
        assert len(open_rows) == 1
        assert open_rows[0]["object"] == "node:k8s-r1-web-gpu-02"
        earlier = rows[0]
        assert earlier["object"] == "node:k8s-r1-web-gpu-01"
        assert earlier["valid_to"] is not None
        assert earlier["valid_to"] == "2026-02-01T00:00:00Z"

    def test_identical_spo_does_not_invalidate(self, conn):
        add_triple(conn, "service:cctv-api", "runs_on", "node:k8s-r1-web-gpu-01",
                   valid_from="2026-01-01T00:00:00Z")
        add_triple(conn, "service:cctv-api", "runs_on", "node:k8s-r1-web-gpu-01",
                   valid_from="2026-01-01T00:00:00Z")
        rows = conn.execute(
            "SELECT object, valid_to FROM triples WHERE subject = ? AND predicate = ?",
            ("service:cctv-api", "runs_on"),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["valid_to"] is None

    def test_no_open_prior_is_untouched(self, conn):
        add_triple(conn, "service:cctv-api", "runs_on", "node:k8s-r1-web-gpu-01",
                   valid_from="2026-01-01T00:00:00Z")
        add_triple(conn, "service:build-api", "runs_on", "node:k8s-r1-web-gpu-02",
                   valid_from="2026-02-01T00:00:00Z")
        open_n = conn.execute(
            "SELECT COUNT(*) FROM triples WHERE valid_to IS NULL").fetchone()[0]
        assert open_n == 2

    def test_kg_index_fact_supersedes_runs_on(self, conn):
        t1 = "cctv-api runs on k8s-r1-web-gpu-01 now"
        t2 = "cctv-api runs on k8s-r1-web-gpu-02 now"
        _insert_fact(conn, 1, t1, "services")
        kg_index_fact(conn, 1, t1, "services", timestamp="2026-01-01T00:00:00Z")
        _insert_fact(conn, 2, t2, "services")
        kg_index_fact(conn, 2, t2, "services", timestamp="2026-02-01T00:00:00Z")
        rows = conn.execute(
            "SELECT object, valid_to FROM triples WHERE predicate = 'runs_on' "
            "AND subject = 'service:cctv-api'").fetchall()
        open_rows = [r for r in rows if r["valid_to"] is None]
        assert len(open_rows) == 1
        assert open_rows[0]["object"] == "node:k8s-r1-web-gpu-02"
        ended = [r for r in rows if r["valid_to"] is not None]
        assert len(ended) == 1
        assert ended[0]["object"] == "node:k8s-r1-web-gpu-01"


# ── Graph expansion into retrieval ───────────────────────────────────────────

class TestGraphExpansion:
    def test_graph_expansion_surfaces_non_lexical_match(self, conn):
        """A query with zero lexical overlap still reaches a fact via a triple.

        Bridge fact indexes drbd+linstor (co_occurs_with). Target fact mentions
        only linstor. Query 'drbd' shares no substring with the target text, so
        keyword scoring would miss it; entity_expand_facts must still return it
        because drbd --triple--> linstor --fact_entities--> target.
        """
        bridge = "drbd and linstor quorum"
        target = "satellite heartbeat recovered after controller restart on linstor"
        query = "drbd"
        assert all(t not in target.lower() for t in query.lower().split())

        _insert_fact(conn, 1, bridge, "storage")
        kg_index_fact(conn, 1, bridge, "storage")
        _insert_fact(conn, 2, target, "storage")
        kg_index_fact(conn, 2, target, "storage")

        # Ended triple must not expand: nginx is linked to drbd but valid_to is set.
        ended_text = "nginx reverse proxy drained after cert rotation"
        _insert_fact(conn, 3, ended_text, "services")
        kg_index_fact(conn, 3, ended_text, "services")
        add_triple(conn, "service:drbd", "mentioned_with", "service:nginx",
                   valid_from="2020-01-01T00:00:00Z")
        invalidate_triple(conn, "service:drbd", "mentioned_with", "service:nginx",
                          ended="2020-06-01T00:00:00Z")
        conn.commit()

        hits = entity_expand_facts(conn, query, limit=10)
        by_id = {h["fact_id"]: h for h in hits}
        assert 2 in by_id, f"1-hop target missing from {hits!r}"
        assert by_id[2]["hops"] == 1
        assert 3 not in by_id, "ended triple must not surface fact 3"


# ── export-links ─────────────────────────────────────────────────────────────

@pytest.fixture
def vault(tmp_path):
    root = tmp_path / "vault"
    for d in ["feedback", "troubleshooting", "domain", "handoffs"]:
        (root / d).mkdir(parents=True)
    (root / "feedback" / "f1.md").write_text(
        "---\nname: drbd lesson\n---\ndrbd and linstor quorum rules; etcd flannel interplay\n")
    (root / "troubleshooting" / "t1.md").write_text("# DRBD\ndrbd linstor split-brain recovery\n")
    (root / "domain" / "storage.md").write_text("# Storage\netcd flannel notes\n")
    # filler files raise N so shared entities stay under the document-frequency cap
    for i, svc in enumerate(["nginx", "redis", "kafka", "mimir"]):
        (root / "feedback" / f"filler{i}.md").write_text(f"note about {svc}\n")
    (root / "handoffs" / "h1.md").write_text("drbd linstor handoff\n")
    return root


class TestExportLinks:
    def test_writes_derived_footers(self, vault):
        cmd_kg_export_links(["--root", str(vault)])
        f1 = (vault / "feedback" / "f1.md").read_text()
        assert "<!-- gaius:related begin -->" in f1
        assert "[[t1]]" in f1
        assert "[[storage]]" in f1          # target-only dir receives inbound links
        assert (vault / "domain" / "storage.md").read_text().count("gaius:related") == 0
        assert "gaius:related" not in (vault / "handoffs" / "h1.md").read_text()

    def test_idempotent(self, vault):
        cmd_kg_export_links(["--root", str(vault)])
        first = (vault / "feedback" / "f1.md").read_text()
        cmd_kg_export_links(["--root", str(vault)])
        assert (vault / "feedback" / "f1.md").read_text() == first

    def test_stale_footer_removed_when_no_links_qualify(self, vault):
        lone = vault / "feedback" / "lonely.md"
        lone.write_text("nothing shared here\n\n<!-- gaius:related begin -->\n"
                        "**Related:** [[ghost]]\n<!-- gaius:related end -->\n")
        cmd_kg_export_links(["--root", str(vault)])
        assert "gaius:related" not in lone.read_text()

    def test_oversized_file_skipped(self, vault):
        big = vault / "feedback" / "big.md"
        big.write_text("drbd linstor etcd flannel\n" + "x" * 16000)
        before = big.read_text()
        cmd_kg_export_links(["--root", str(vault)])
        assert big.read_text() == before

    def test_weak_incident_entities_cannot_stand_alone(self, vault):
        # Two notes sharing ONLY an incident word (split-brain) must not link —
        # same failure class ≠ related subsystem. But incident + concrete
        # entity is legitimate evidence and must link.
        (vault / "feedback" / "only_incident_a.md").write_text("etcd hit split-brain today\n")
        (vault / "feedback" / "only_incident_b.md").write_text("mysql split-brain recovered\n")
        cmd_kg_export_links(["--root", str(vault)])
        a = (vault / "feedback" / "only_incident_a.md").read_text()
        assert "only_incident_b" not in a  # split-brain alone doesn't join etcd to mysql
        # t1 (drbd linstor split-brain) ↔ f1 (drbd linstor ...) share 2 strong
        # entities — still linked
        assert "[[t1]]" in (vault / "feedback" / "f1.md").read_text()


# ── Opt-in LLM relation extraction ───────────────────────────────────────────

_LLM_MISS_FACT = "traefik fronts grafana behind oauth2-proxy"


class TestLlmExtract:
    """LLM path is explicit-only, provenance-tagged, and fail-closed on junk."""

    def test_regex_does_not_capture_fronts(self):
        assert extract_relations(_LLM_MISS_FACT) == []

    def test_llm_path_writes_typed_triple(self, conn, monkeypatch):
        # Fenced JSON is the usual chat-completions wrapping; parser must accept it.
        monkeypatch.setattr(kg, "_llm_complete", lambda prompt, **kwargs: (
            "```json\n" + json.dumps([{
                "subject": "service:traefik",
                "predicate": "fronts",
                "object": "service:grafana",
                "confidence": 0.91,
            }]) + "\n```"
        ))
        _insert_fact(conn, 1, _LLM_MISS_FACT, "services")
        n = llm_extract_index_fact(conn, 1, _LLM_MISS_FACT, "services")
        conn.commit()
        assert n == 1
        row = conn.execute(
            "SELECT subject, predicate, object, source, confidence, source_fact_id "
            "FROM triples WHERE source = ?",
            (LLM_EXTRACT_SOURCE,),
        ).fetchone()
        assert row["subject"] == "service:traefik"
        assert row["predicate"] == "fronts"
        assert row["object"] == "service:grafana"
        assert row["source"] == "llm_extract"
        assert row["confidence"] == pytest.approx(0.91)
        assert row["source_fact_id"] == 1
        fe = {r[0] for r in conn.execute("SELECT entity_id FROM fact_entities").fetchall()}
        assert {"service:traefik", "service:grafana"} <= fe

    def test_malformed_llm_response_writes_nothing(self, conn, monkeypatch, capsys):
        _insert_fact(conn, 1, _LLM_MISS_FACT, "services")
        junk = [
            "NOT JSON sorry",
            "",
            "{]",
            "null",
            '{"subject": "service:traefik"}',
            "```\nnope\n```",
        ]
        for raw in junk:
            monkeypatch.setattr(kg, "_llm_complete", lambda prompt, r=raw, **kwargs: r)
            n = llm_extract_index_fact(conn, 1, _LLM_MISS_FACT, "services")
            assert n == 0
        assert conn.execute("SELECT COUNT(*) FROM triples").fetchone()[0] == 0
        err = capsys.readouterr().err
        assert "llm_extract" in err
        assert "skipped" in err

    def test_llm_exception_degrades_safely(self, conn, monkeypatch, capsys):
        def boom(prompt, **kwargs):
            raise RuntimeError("endpoint down")
        monkeypatch.setattr(kg, "_llm_complete", boom)
        _insert_fact(conn, 1, _LLM_MISS_FACT, "services")
        n = llm_extract_index_fact(conn, 1, _LLM_MISS_FACT, "services")
        assert n == 0
        assert conn.execute("SELECT COUNT(*) FROM triples").fetchone()[0] == 0
        assert "skipped" in capsys.readouterr().err

    def test_partial_bad_tuples_do_not_corrupt(self, conn, monkeypatch):
        monkeypatch.setattr(kg, "_llm_complete", lambda prompt, **kwargs: json.dumps([
            {"subject": "nope", "predicate": "fronts", "object": "also-nope", "confidence": 0.9},
            {"subject": "service:traefik", "predicate": "fronts",
             "object": "service:grafana", "confidence": 0.8},
            {"subject": "service:traefik", "predicate": "co_occurs_with",
             "object": "service:grafana", "confidence": 0.99},
            {"subject": "service:traefik", "predicate": "fronts!",
             "object": "service:grafana", "confidence": 0.9},
        ]))
        _insert_fact(conn, 1, _LLM_MISS_FACT, "services")
        n = llm_extract_index_fact(conn, 1, _LLM_MISS_FACT, "services")
        assert n == 1
        rows = conn.execute("SELECT predicate, source FROM triples").fetchall()
        assert len(rows) == 1
        assert rows[0]["predicate"] == "fronts"
        assert rows[0]["source"] == "llm_extract"

    def test_kg_index_fact_does_not_call_llm(self, conn, monkeypatch):
        def boom(prompt, **kwargs):
            raise AssertionError("LLM must not run on the automatic kg_index_fact path")
        monkeypatch.setattr(kg, "_llm_complete", boom)
        _insert_fact(conn, 1, _LLM_MISS_FACT, "services")
        kg_index_fact(conn, 1, _LLM_MISS_FACT, "services")
        n = conn.execute(
            "SELECT COUNT(*) FROM triples WHERE source = ?", (LLM_EXTRACT_SOURCE,)
        ).fetchone()[0]
        assert n == 0
        # regex still produced no typed fronts edge
        typed = conn.execute(
            "SELECT COUNT(*) FROM triples WHERE predicate = 'fronts'"
        ).fetchone()[0]
        assert typed == 0

    def test_automatic_write_path_does_not_reference_llm_extract(self):
        facts_src = Path(__file__).parent.parent / "gaius" / "facts.py"
        text = facts_src.read_text()
        assert "llm_extract" not in text
        assert "llm_extract_index_fact" not in text
        assert "kg_index_fact" in text

    def test_cmd_kg_llm_extract_fact_id(self, tmp_path, monkeypatch, capsys):
        monkeypatch.setattr(_gaius_mod, "DB_PATH", tmp_path / "facts.db")
        monkeypatch.setattr(kg, "_llm_complete", lambda prompt, **kwargs: json.dumps([{
            "subject": "service:traefik",
            "predicate": "fronts",
            "object": "service:grafana",
            "confidence": 0.7,
        }]))
        conn = init_db(tmp_path / "facts.db")
        _insert_fact(conn, 1, _LLM_MISS_FACT, "services")
        conn.commit()
        conn.close()
        rc = kg.cmd_kg(["llm-extract", "--fact-id", "1"])
        assert rc == 0
        row = sqlite3.connect(str(tmp_path / "facts.db")).execute(
            "SELECT subject, predicate, object, source FROM triples "
            "WHERE source = 'llm_extract'"
        ).fetchone()
        assert row == ("service:traefik", "fronts", "service:grafana", "llm_extract")
        out = capsys.readouterr().out
        assert "llm_extract" in out


# ── export-graph (entities/triples → native Obsidian notes) ──────────────────

class TestExportGraph:
    def test_live_wikilinks_omit_superseded_triple(self, tmp_path, monkeypatch):
        """Fixture KG: live edges become [[wikilink]]s; a superseded relation does not."""
        db = tmp_path / "facts.db"
        monkeypatch.setattr(_gaius_mod, "DB_PATH", db)
        conn = init_db(db)
        upsert_entity(conn, "service:cctv-api", "cctv-api", "service", "services")
        upsert_entity(conn, "node:k8s-r1-web-gpu-01", "k8s-r1-web-gpu-01", "node")
        upsert_entity(conn, "node:k8s-r1-web-gpu-02", "k8s-r1-web-gpu-02", "node")
        upsert_entity(conn, "service:traefik", "traefik", "service")
        add_triple(conn, "service:cctv-api", "runs_on", "node:k8s-r1-web-gpu-01",
                   valid_from="2026-01-01T00:00:00Z")
        add_triple(conn, "service:cctv-api", "runs_on", "node:k8s-r1-web-gpu-02",
                   valid_from="2026-02-01T00:00:00Z")
        add_triple(conn, "service:cctv-api", "mentioned_with", "service:traefik",
                   valid_from="2026-03-01T00:00:00Z")
        conn.commit()

        out = tmp_path / "kg-graph"
        monkeypatch.setattr(kg, "MEMORY_DIR", tmp_path / "vault")
        kg.cmd_kg(["export-graph", "--out", str(out)])

        api = (out / "cctv-api.md").read_text()
        assert api.startswith("---\n")
        assert "gaius_export: graph" in api
        assert "type: service" in api
        assert 'entity_id: "service:cctv-api"' in api
        assert "[[k8s-r1-web-gpu-02]]" in api
        assert "[[traefik]]" in api
        assert "**runs_on**" in api
        assert "**mentioned_with**" in api
        assert "since 2026-02-01" in api
        # Superseded runs_on → gpu-01 must not render as a live wikilink.
        assert "[[k8s-r1-web-gpu-01]]" not in api

        gpu2 = (out / "k8s-r1-web-gpu-02.md").read_text()
        assert "type: node" in gpu2
        assert "[[cctv-api]]" in gpu2
        assert "**runs_on**" in gpu2

        gpu1 = (out / "k8s-r1-web-gpu-01.md").read_text()
        assert "[[cctv-api]]" not in gpu1

        traefik = (out / "traefik.md").read_text()
        assert "[[cctv-api]]" in traefik

        live_targets = []
        for md in out.glob("*.md"):
            live_targets.extend(re.findall(r"\[\[([^\]]+)\]\]", md.read_text()))
        assert "k8s-r1-web-gpu-02" in live_targets
        assert "traefik" in live_targets
        assert "cctv-api" in live_targets
        assert "k8s-r1-web-gpu-01" not in live_targets

        # Isolated subdirectory: does not rewrite vault memory files.
        assert list(tmp_path.glob("*.md")) == []
        assert not (tmp_path / "vault").exists()
