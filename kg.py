"""gaius.kg — Knowledge Graph subsystem (entities, relations, triples).

Extracted from gaius._core (2026-06-28) as the first step of the _core.py split.
Follows the same pattern as gaius.parsers: this module imports the few shared
foundation symbols it needs from gaius._core, and _core re-imports the public
names at the bottom of the file (after they are defined) so the cycle is broken
by import ordering and `from gaius._core import kg_index_fact` (etc.) keeps working.

Entity/relation extraction, triple storage with temporal validity, co-occurrence
edges, and the `gaius kg` command. extract_entities is consumed by kg_index_fact
(write path), route_suggest/_entity_domain_votes (domain routing), export-links,
and entity_expand_facts (retrieval). entity_expand_facts walks live triples and
fact_entities and is unioned into gaius_search (mcp_server) and cmd_inject's
corpus-fact candidate pool (landscape) — additive, never a replacement for
lexical/BM25 ranking. infra_entity_boost in scoring.py is a standalone regex
over query text and does not call this module.
"""

import argparse
import json
import math
import re
import sys
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

# Foundation symbols owned by _core. All are defined well before _core's bottom
# `from gaius.kg import ...` (line ~8618), so this top-level import resolves
# against the partially-initialised _core module — the proven parsers.py pattern.
from gaius._core import _gaius_cfg, init_db, BOLD, RESET, MEMORY_DIR


_BUILTIN_ENTITY_PATTERNS: dict[str, str] = {
    # K8s node naming convention (3-5 short dash-joined segments ending in a
    # 2-3 digit ordinal, e.g. k8s-r1-web-gpu-01). Segments capped at 4 chars —
    # longer segments are prose slugs, not node names. The pre-2026-07-03
    # pattern required letter-only leading segments and 5 segments exactly — it
    # never matched names like "k8s-..." (digit in segment) and left the KG
    # without a single node entity. Customize via entities.patterns in config.
    "node":      r'\b(?:[a-z][a-z0-9]{0,3}-){3,5}\d{2,3}\b',
    # Widely-used infrastructure software (generic products only — deployment-specific
    # names belong in entities.patterns in config; see presets/k8s.yaml).
    # Compound-product guards: "Grafana Alloy/Loki/Mimir/Tempo" is a mention of
    # the second product, not the Grafana dashboard; "Docker Hub" is a registry,
    # not the docker runtime.
    "service":   r'\b(?:traefik|nginx|haproxy|envoy|istio|cert-manager|oauth2-proxy|keycloak|authelia'
                 r'|grafana(?!\s+(?:alloy|loki|mimir|tempo))|prometheus|thanos|loki|mimir|alloy|otel-collector|jaeger|tempo'
                 r'|jupyterlab|gitea|forgejo|gitlab|argocd|fluxcd'
                 r'|timescaledb|postgresql|postgres|mariadb|mysql|redis|mongodb|elasticsearch|opensearch|kibana'
                 r'|clickhouse|couchdb|cassandra|memcached|rabbitmq|kafka|redpanda|nats'
                 r'|etcd|coredns|flannel|multus|cilium|calico|metallb'
                 r'|longhorn|linstor|drbd|seaweedfs|minio|ceph|rook|velero'
                 r'|headscale|tailscale|wireguard|nebula|cloudflared'
                 r'|openbao|tetragon|falco|osquery|kube-bench|splunk'
                 r'|ollama|containerd|docker(?!\s+hub)|podman|helm|k3s|kubevirt|kuberay'
                 r'|technitium|hedgedoc|headlamp|piraeus)\b',
    # Namespace mentions: HIGH-PRECISION anchors only ("kubectl ... -n X",
    # "--namespace X", "in namespace X"). Looser forms flood the graph with
    # prose false positives — "X namespace"/"namespace X" catch adjectives/
    # verbs, the colon form ("namespace: X") catches Tetragon Linux-ns
    # selectors and YAML listings, and a bare "-n X" catches every shell flag
    # (grep -n, sort -n) — so the short flag requires a k8s CLI word earlier on
    # the same line. All measured on a 13K-fact corpus; precision wins over
    # recall here. First non-empty group = the name.
    "namespace": r'\b(?:in|into)\s+namespace\s+([a-z][a-z0-9-]{1,30})\b'
                 r'|\b(?:kubectl|helm|k9s|kubens|oc)\b[^\n]{0,120}?\s-n[= ]([a-z][a-z0-9-]{1,30})\b'
                 r'|(?:^|\s)--namespace[= ]([a-z][a-z0-9-]{1,30})\b',
    # Incident / failure vocabulary (generic; high-frequency prose words like
    # "timeout"/"degraded" deliberately excluded — they drown the graph)
    "incident":  r'\b(?:cascade|outage|split-brain|quorum[\s-]loss|crashloop(?:backoff)?|oomkill(?:ed)?|deadlock|unreachable|data[\s-]loss)\b',
    # CVE identifiers — highest-precision entity type
    "cve":       r'\bCVE-\d{4}-\d{4,7}\b',
    # Model-name convention like gemma4-31b / llama-3-70b / qwen2-72b — middle
    # segments may be bare version numbers ("-3-"). pvc- excluded: K8s PVC
    # resource names (pvc-273b...) match the size suffix.
    "model":     r'\b(?!pvc-)[a-z][\w.]*-(?:[\w.]+-)*\d{1,3}b\b',
}

# Alias → canonical entity-name merges, applied post-extraction. Builtins cover
# generic morphology (verb forms, product-name variants); deployment-specific
# aliases (short node names, brand↔codename) belong in entities.aliases in
# config. Without this, one real-world thing splits into twin entities and
# every query silently misses half its facts.
_BUILTIN_ALIASES = {
    "postgres": "postgresql",
    "oomkilled": "oomkill",
    "crashloopbackoff": "crashloop",
}


def _load_entity_aliases() -> dict:
    """Merge builtin + config alias maps (config wins on conflicts).

    Config schema:
      entities:
        aliases:
          acme-web-platform: awp
          web-gpu-01: k8s-r1-web-gpu-01
    """
    aliases = dict(_BUILTIN_ALIASES)
    cfg = _gaius_cfg.get("entities", {}).get("aliases", {}) or {}
    aliases.update({str(k).lower(): str(v).lower() for k, v in cfg.items()})
    return aliases


_ENTITY_ALIASES = _load_entity_aliases()

# Captured entity names that are prose artifacts, not entities (the context-
# anchored namespace patterns can capture a determiner, preposition, verb, or
# adverb: "this namespace", "in namespace X", "namespace is broken").
_NAME_STOPWORDS = {
    "the", "a", "an", "this", "that", "these", "those", "same", "new", "old",
    "each", "every", "all", "any", "some", "no", "not", "own", "its", "their",
    "your", "our", "my", "one", "wrong", "right", "which", "whole", "entire",
    "in", "into", "per", "from", "to", "of", "for", "with", "between",
    "across", "on", "at", "by", "under", "over", "via",
    "is", "was", "are", "were", "be", "been", "being", "has", "have", "had",
    "do", "does", "did", "will", "would", "can", "could", "should", "shall",
    "may", "might", "must", "now", "then", "here", "there", "also", "only",
    "still", "just", "yet", "again", "already", "and", "or", "but", "if",
    "as", "so", "than", "too", "very", "it", "when", "where", "gets", "got",
    "ok", "yes", "true", "false", "null", "none",
}


def _load_entity_patterns() -> dict:
    """Build entity regex patterns from config, merging with built-in baseline.

    Config schema (in ~/.gaius/config.yaml):
      entities:
        preset: k8s        # "k8s" (default) or "none" to disable built-ins
        patterns:          # additional or override patterns
          service: '\\b(?:my-service|other-service)\\b'
          node: '\\bmy-node-prefix-\\d+\\b'
    """
    cfg_entities = _gaius_cfg.get("entities", {})
    preset = cfg_entities.get("preset", "k8s")
    custom_patterns: dict = cfg_entities.get("patterns", {})

    base: dict[str, str] = {}
    if preset != "none":
        base = dict(_BUILTIN_ENTITY_PATTERNS)

    base.update(custom_patterns)

    compiled: dict = {}
    for name, pattern in base.items():
        try:
            compiled[name] = re.compile(pattern, re.I)
        except re.error as e:
            print(f"[gaius] warning: invalid entity pattern '{name}': {e}", file=sys.stderr)
    return compiled


_ENTITY_PATTERNS = _load_entity_patterns()

# Relationship patterns: (subject_type, predicate, object_type, regex)
_RELATION_PATTERNS = [
    # "X runs on Y" / "X deployed on Y"
    (re.compile(r'(\b[\w-]+(?:-api|executor|proxy)\b)\s+(?:runs?|deployed|scheduled)\s+(?:on|to)\s+(k8s-[\w-]+)', re.I),
     "service", "runs_on", "node"),
    # "X uses Y" storage
    (re.compile(r'(\b[\w-]+\b)\s+(?:uses?|on|backed by)\s+(block-\w+)', re.I),
     "service", "uses_storage", "storage"),
    # "X in namespace Y"
    (re.compile(r'(\b[\w-]+(?:-api|executor|proxy)\b)\s+(?:in|namespace)\s+(\w+)\s+namespace', re.I),
     "service", "in_namespace", "namespace"),
]


def _extract_entities_spans(text: str) -> list[tuple[str, str, str, int]]:
    """Extract (entity_id, entity_name, entity_type, first_offset) from text.

    Patterns may use capture groups (e.g. the context-anchored namespace pattern);
    the first non-empty group is the entity name, otherwise the whole match.
    Captured names that are prose stopwords are dropped; aliases are canonicalized
    (postgres → postgresql, short node names → full names via config).
    first_offset is the character position of the entity's first mention — used
    for proximity-windowed co-occurrence pairing.
    """
    entities = []
    seen = set()
    for etype, pattern in _ENTITY_PATTERNS.items():
        for match in pattern.finditer(text):
            if match.groups():
                name = next((g for g in match.groups() if g), None)
                if not name:
                    continue
            else:
                name = match.group(0)
            name = name.lower().strip()
            if not name or name in _NAME_STOPWORDS:
                continue
            name = _ENTITY_ALIASES.get(name, name)
            eid = f"{etype}:{name}"
            if eid not in seen:
                seen.add(eid)
                entities.append((eid, name, etype, match.start()))
    return entities


def extract_entities(text: str) -> list[tuple[str, str, str]]:
    """Extract (entity_id, entity_name, entity_type) tuples from text. See
    _extract_entities_spans for extraction semantics."""
    return [(eid, name, etype) for eid, name, etype, _pos in _extract_entities_spans(text)]


def extract_relations(text: str) -> list[tuple[str, str, str, str, str]]:
    """Extract (subject_id, predicate, object_id, subject_type, object_type) from text."""
    relations = []
    for pattern, subj_type, predicate, obj_type in _RELATION_PATTERNS:
        for match in pattern.finditer(text):
            subj_name = match.group(1).lower().strip()
            obj_name = match.group(2).lower().strip()
            subj_id = f"{subj_type}:{subj_name}"
            obj_id = f"{obj_type}:{obj_name}"
            relations.append((subj_id, predicate, obj_id, subj_type, obj_type))
    return relations


def upsert_entity(conn: sqlite3.Connection, entity_id: str, name: str, etype: str, domain: str = None):
    """Insert entity if not exists."""
    conn.execute("""
        INSERT OR IGNORE INTO entities (id, name, type, domain) VALUES (?, ?, ?, ?)
    """, (entity_id, name, etype, domain))


# Provenance tag for the opt-in LLM extractor (gaius kg llm-extract). Regex
# triples leave source NULL so the two paths can be audited independently.
LLM_EXTRACT_SOURCE = "llm_extract"


def add_triple(conn: sqlite3.Connection, subject: str, predicate: str, obj: str,
               valid_from: str = None, confidence: float = 1.0,
               source_session: str = None, source_agent: str = None, source_fact_id: int = None,
               source: str = None):
    """Add a relationship triple. Deduplicates by (subject, predicate, object, valid_from).

    If an open triple (valid_to IS NULL) already exists for the same
    (subject, predicate) with a different object, that prior row is
    invalidated rather than left concurrent — Graphiti-style supersession,
    applied here as a rule (no LLM on the write path). Identical (s, p, o)
    is unchanged: the existing exact-row dedup still short-circuits. No
    open prior for that pair is a no-op on invalidation.

    `source` is extraction provenance (e.g. llm_extract). The regex indexer
    leaves it NULL; only the explicit LLM path sets it.
    """
    existing = conn.execute(
        "SELECT id FROM triples WHERE subject = ? AND predicate = ? AND object = ? AND valid_from IS ?",
        (subject, predicate, obj, valid_from)
    ).fetchone()
    if existing:
        return
    priors = conn.execute(
        "SELECT DISTINCT object FROM triples "
        "WHERE subject = ? AND predicate = ? AND valid_to IS NULL AND object != ?",
        (subject, predicate, obj),
    ).fetchall()
    for row in priors:
        invalidate_triple(conn, subject, predicate, row[0], ended=valid_from,
                          commit=False)
    conn.execute("""
        INSERT INTO triples (subject, predicate, object, valid_from, confidence,
                            source_session, source_agent, source_fact_id, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, (subject, predicate, obj, valid_from, confidence,
          source_session, source_agent, source_fact_id, source))


def invalidate_triple(conn: sqlite3.Connection, subject: str, predicate: str, obj: str,
                      ended: str = None, commit: bool = True):
    """Mark a triple as ended (set valid_to). Does not delete — preserves history.

    commit=True (default) matches the CLI verb, which is a one-shot write.
    add_triple passes commit=False so supersession stays in the caller's
    transaction (kg_index_fact commits once per index run).
    """
    if ended is None:
        ended = datetime.now(timezone.utc).isoformat()
    conn.execute("""
        UPDATE triples SET valid_to = ? WHERE subject = ? AND predicate = ? AND object = ? AND valid_to IS NULL
    """, (ended, subject, predicate, obj))
    if commit:
        conn.commit()


def add_cooccurrence(conn: sqlite3.Connection, subject: str, predicate: str, obj: str,
                     valid_from: str = None, confidence: float = 0.6,
                     source_session: str = None, source_agent: str = None,
                     source_fact_id: int = None):
    """Insert or reinforce an aggregated co-occurrence edge.

    Unlike add_triple (temporal — a new (s, p, o, valid_from) inserts; an open
    (s, p) with a different object is invalidated), co-occurrence edges
    aggregate: one active row per (s, p, o),
    with weight = number of facts that mentioned the pair together. Weight is
    the edge-strength signal for kg query ranking and export-links."""
    row = conn.execute(
        "SELECT id FROM triples WHERE subject = ? AND predicate = ? AND object = ? AND valid_to IS NULL",
        (subject, predicate, obj)).fetchone()
    if row:
        conn.execute("UPDATE triples SET weight = COALESCE(weight, 1) + 1 WHERE id = ?", (row[0],))
    else:
        conn.execute("""
            INSERT INTO triples (subject, predicate, object, valid_from, confidence,
                                source_session, source_agent, source_fact_id, weight)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)
        """, (subject, predicate, obj, valid_from, confidence,
              source_session, source_agent, source_fact_id))


# Co-occurrence predicates are deliberately WEAK: two entities appearing in the
# same fact proves only that they were mentioned together, so co-occurrence
# emits co_occurs_with (same type) / mentioned_with (different types) — always
# symmetric, canonical subject = lexicographically smaller id. Strong semantics
# (affected_by, runs_on, uses_storage) are reserved for the explicit
# _RELATION_PATTERNS, which match an actual verb phrase. The adversarial audit
# of the first rebuild (2026-07-03) caught co-occurrence-derived affected_by
# asserting that postgresql was hit by a Splunk CVE because both appeared in
# one threat-intel fact — a class of misattribution this rule eliminates.

# Types excluded from co-occurrence pairing (they appear in too many facts to
# carry edge signal — e.g. the posting agent's own name). They still get
# entities + fact_entities rows, so retrieval and export-links can use them.
_COOCCUR_EXCLUDED_TYPES = {"agent", "skill"}

# Per-fact cap on entities eligible for pairing: C(8,2)=28 edges max per fact.
# kg index reports how many entity slots the cap dropped (no silent truncation).
_MAX_COOCCUR_ENTITIES = 8

# Only pair entities whose first mentions sit within this many characters of
# each other. Long multi-topic facts (incident timelines, audit dumps) otherwise
# pair a header entity with an unrelated footnote entity.
_COOCCUR_WINDOW_CHARS = 300


def refresh_entity_domains(conn: sqlite3.Connection):
    """Set each entity's domain to the majority domain of its linked facts
    (ignoring 'general' unless it is the only domain seen). Uses fact_entities;
    entities with no fact links keep their first-insert domain."""
    conn.execute("""
        UPDATE entities SET domain = COALESCE(
            (SELECT f.domain FROM fact_entities fe JOIN facts f ON f.id = fe.fact_id
             WHERE fe.entity_id = entities.id AND f.tombstoned_at IS NULL AND f.domain != 'general'
             GROUP BY f.domain ORDER BY COUNT(*) DESC, f.domain LIMIT 1),
            (SELECT f.domain FROM fact_entities fe JOIN facts f ON f.id = fe.fact_id
             WHERE fe.entity_id = entities.id AND f.tombstoned_at IS NULL
             GROUP BY f.domain ORDER BY COUNT(*) DESC, f.domain LIMIT 1),
            domain)
    """)


def kg_index_fact(conn: sqlite3.Connection, fact_id: int, fact_text: str, domain: str,
                  session_uuid: str = None, agent: str = None, timestamp: str = None) -> int:
    """Extract entities and relations from a fact and add to the KG.

    - every extracted entity → entities row + fact_entities membership row
      (relation-derived entities included — the first rebuild left them without
      fact links, breaking the every-entity-has-a-fact invariant)
    - explicit relation patterns → temporal triples with strong predicates
    - co-occurrence within _COOCCUR_WINDOW_CHARS → weight-aggregated SYMMETRIC
      weak edges only (co_occurs_with / mentioned_with), capped at
      _MAX_COOCCUR_ENTITIES eligible entities per fact; returns the number of
      entity slots dropped by the cap
    - stamps facts.kg_indexed_at so incremental `kg index` runs never
      double-count a fact's pairs (weight aggregation is not idempotent)
    """
    entities = _extract_entities_spans(fact_text)
    for eid, name, etype, _pos in entities:
        upsert_entity(conn, eid, name, etype, domain)
        if fact_id is not None:
            conn.execute("INSERT OR IGNORE INTO fact_entities (fact_id, entity_id) VALUES (?, ?)",
                         (fact_id, eid))

    # Explicit relation patterns (regex only — LLM extract is never called here)
    relations = extract_relations(fact_text)
    for subj_id, predicate, obj_id, subj_type, obj_type in relations:
        upsert_entity(conn, subj_id, subj_id.split(":", 1)[1], subj_type, domain)
        upsert_entity(conn, obj_id, obj_id.split(":", 1)[1], obj_type, domain)
        if fact_id is not None:
            conn.execute("INSERT OR IGNORE INTO fact_entities (fact_id, entity_id) VALUES (?, ?)",
                         (fact_id, subj_id))
            conn.execute("INSERT OR IGNORE INTO fact_entities (fact_id, entity_id) VALUES (?, ?)",
                         (fact_id, obj_id))
        add_triple(conn, subj_id, predicate, obj_id,
                   valid_from=timestamp, source_session=session_uuid,
                   source_agent=agent, source_fact_id=fact_id)

    # Weak co-occurrence: entities first-mentioned near each other are related.
    eligible = [(eid, etype, pos) for eid, _name, etype, pos in entities
                if etype not in _COOCCUR_EXCLUDED_TYPES]
    skipped = max(0, len(eligible) - _MAX_COOCCUR_ENTITIES)
    eligible = eligible[:_MAX_COOCCUR_ENTITIES]
    for i in range(len(eligible)):
        for j in range(i + 1, len(eligible)):
            (id_a, type_a, pos_a), (id_b, type_b, pos_b) = eligible[i], eligible[j]
            if abs(pos_a - pos_b) > _COOCCUR_WINDOW_CHARS:
                continue
            predicate = "co_occurs_with" if type_a == type_b else "mentioned_with"
            subj, obj = sorted((id_a, id_b))
            add_cooccurrence(conn, subj, predicate, obj,
                             valid_from=timestamp, source_session=session_uuid,
                             source_agent=agent, source_fact_id=fact_id)

    if fact_id is not None:
        conn.execute("UPDATE facts SET kg_indexed_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = ?",
                     (fact_id,))
    return skipped


def entity_expand_facts(conn: sqlite3.Connection, query_text: str,
                        limit: int = 10) -> list[dict]:
    """Return extra candidate fact ids ranked by KG triple-path relevance.

    Generalizes route_suggest / _entity_domain_votes: extract_entities from
    query_text, find facts linked through fact_entities (0-hop membership),
    then walk live triples in both directions and join fact_entities again
    (1-hop neighbors). Callers UNION these ids into an existing lexical/BM25
    pool; this function does not rank, replace, or filter that pool.

    Each item is ``{"fact_id": int, "relevance": float, "hops": int}``.
    hops=0 facts mention a query entity; hops=1 facts mention a neighbor
    reached via a currently-valid triple. Returns [] when fact_entities is
    missing, nothing extracts, or nothing links.
    """
    has_fe = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='fact_entities'"
    ).fetchone()[0]
    if not has_fe or limit <= 0 or not (query_text or "").strip():
        return []
    ents = extract_entities(query_text)
    if not ents:
        return []
    seed_ids = [e[0] for e in ents]
    ph = ",".join("?" * len(seed_ids))

    ranked: dict[int, tuple[int, float]] = {}
    # 0-hop: facts that mention a query entity (fact_entities membership).
    for row in conn.execute(
        "SELECT fe.fact_id, COUNT(*) FROM fact_entities fe "
        "JOIN facts f ON f.id = fe.fact_id "
        f"WHERE fe.entity_id IN ({ph}) AND f.tombstoned_at IS NULL "
        "AND (f.outcome IS NULL OR f.outcome != 'rejected') "
        "GROUP BY fe.fact_id",
        seed_ids,
    ):
        ranked[int(row[0])] = (0, 10.0 * float(row[1]))

    has_tr = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='triples'"
    ).fetchone()[0]
    if has_tr:
        now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        neighbors: dict[str, float] = {}
        seed_set = set(seed_ids)
        for row in conn.execute(
            f"SELECT subject, object, COALESCE(weight, 1), COALESCE(confidence, 1.0) "
            f"FROM triples WHERE (subject IN ({ph}) OR object IN ({ph})) "
            "AND (valid_from IS NULL OR valid_from <= ?) "
            "AND (valid_to IS NULL OR valid_to > ?)",
            seed_ids + seed_ids + [now, now],
        ):
            subj, obj, weight, conf = row[0], row[1], row[2], row[3]
            edge = float(weight or 1) * float(conf or 1.0)
            if subj in seed_set and obj not in seed_set:
                neighbors[obj] = max(neighbors.get(obj, 0.0), edge)
            if obj in seed_set and subj not in seed_set:
                neighbors[subj] = max(neighbors.get(subj, 0.0), edge)
        if neighbors:
            n_ids = list(neighbors)
            nph = ",".join("?" * len(n_ids))
            for row in conn.execute(
                "SELECT fe.fact_id, fe.entity_id FROM fact_entities fe "
                "JOIN facts f ON f.id = fe.fact_id "
                f"WHERE fe.entity_id IN ({nph}) AND f.tombstoned_at IS NULL "
                "AND (f.outcome IS NULL OR f.outcome != 'rejected')",
                n_ids,
            ):
                fid = int(row[0])
                edge = neighbors.get(row[1], 0.0)
                prev = ranked.get(fid)
                if prev is None:
                    ranked[fid] = (1, edge)
                elif prev[0] > 0:
                    ranked[fid] = (1, max(prev[1], edge))

    items = [
        {"fact_id": fid, "hops": hops, "relevance": rel}
        for fid, (hops, rel) in ranked.items()
    ]
    items.sort(key=lambda x: (x["hops"], -x["relevance"], x["fact_id"]))
    return items[:limit]


# ── Opt-in LLM relation extraction (never on the automatic write path) ──────
#
# Regex extract_relations stays the default zero-cost indexer. This pass is
# invoked only by `gaius kg llm-extract` and writes through add_triple with
# source='llm_extract' so those rows can be audited or rolled back on their own.

_LLM_EXTRACT_SYSTEM = (
    "You extract typed knowledge-graph triples from ops facts. "
    "Reply with a JSON array only — no markdown, no prose. "
    'Each element is {"subject":"type:name","predicate":"snake_case",'
    '"object":"type:name","confidence":0.0}. '
    "Prefer the provided entity ids. Never emit co_occurs_with or mentioned_with. "
    "If nothing typed is present, return []."
)
_LLM_FACT_CHARS = 4000
_LLM_EXTRACT_BATCH_CAP = 100
_LLM_WEAK_PREDICATES = frozenset({"co_occurs_with", "mentioned_with"})
_LLM_PREDICATE_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
_LLM_ENTITY_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,20}:[a-z0-9][a-z0-9._-]{0,80}$", re.I)
_LLM_JSON_ARRAY_RE = re.compile(r"\[.*\]", re.DOTALL)


def _llm_complete(prompt: str, endpoint: str = None, model: str = None) -> str:
    """POST to an OpenAI-compatible /v1/chat/completions endpoint.

    Same urllib.request convention as gaius.record.record_openai_compatible
    (vLLM / Ollama / llama.cpp). Not used by kg_index_fact.
    """
    import urllib.request

    endpoint = endpoint or _gaius_cfg.get("vllm_endpoint") or _gaius_cfg.get("endpoint")
    if not endpoint:
        raise RuntimeError(
            "llm_extract: set vllm_endpoint or endpoint in config, or pass --endpoint"
        )
    model = model or _gaius_cfg.get("model") or "unknown"
    api_key = _gaius_cfg.get("api_key") or ""
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = json.dumps({
        "model": model,
        "messages": [
            {"role": "system", "content": _LLM_EXTRACT_SYSTEM},
            {"role": "user", "content": prompt},
        ],
        "max_tokens": 1024,
        "temperature": 0,
    }).encode()
    req = urllib.request.Request(
        f"{endpoint.rstrip('/')}/v1/chat/completions",
        data=payload, headers=headers, method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.loads(resp.read())
    return (data["choices"][0]["message"]["content"] or "").strip()


def _llm_extract_log(msg: str) -> None:
    print(f"[gaius] llm_extract: {msg}", file=sys.stderr)


def parse_llm_extract_payload(raw: str) -> list:
    """Parse an LLM reply into a list of relation dicts. Never raises.

    Malformed / non-array payloads log and return []. A wrapping
    {"relations": [...]} object is accepted; anything else is skipped.
    """
    if not raw or not isinstance(raw, str):
        _llm_extract_log("empty LLM response; skipped")
        return []
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    data = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        match = _LLM_JSON_ARRAY_RE.search(text)
        if match:
            try:
                data = json.loads(match.group(0))
            except json.JSONDecodeError as e:
                _llm_extract_log(f"malformed JSON ({e}); skipped")
                return []
        else:
            _llm_extract_log("malformed JSON; skipped")
            return []
    if isinstance(data, dict) and isinstance(data.get("relations"), list):
        data = data["relations"]
    if not isinstance(data, list):
        _llm_extract_log("expected a JSON array; skipped")
        return []
    return data


def _fact_entity_vocab(conn: sqlite3.Connection, text: str) -> dict:
    """Map lowercased names/ids to canonical entity ids for this fact."""
    vocab = {}
    for eid, name, _etype in extract_entities(text):
        vocab[eid.lower()] = eid
        vocab[name.lower()] = eid
    if conn is not None:
        text_l = text.lower()
        try:
            rows = conn.execute("SELECT id, name FROM entities").fetchall()
        except sqlite3.Error:
            rows = []
        for row in rows:
            eid, name = row[0], row[1]
            if name and name.lower() in text_l:
                vocab[eid.lower()] = eid
                vocab[name.lower()] = eid
    return vocab


def _resolve_llm_entity(raw, vocab: dict, text: str):
    """Bind an LLM subject/object to a known entity id, or None to skip."""
    if not isinstance(raw, str):
        return None
    key = raw.strip().lower()
    if not key:
        return None
    if key in vocab:
        return vocab[key]
    if ":" in key:
        etype, name = key.split(":", 1)
        if not etype or not name:
            return None
        if name in vocab:
            return vocab[name]
        if _LLM_ENTITY_ID_RE.match(key) and re.search(
            r"(?<![a-z0-9_-])" + re.escape(name) + r"(?![a-z0-9_-])", text.lower()
        ):
            return f"{etype}:{name}"
    return None


def _coerce_confidence(value):
    if value is None:
        return 0.5
    try:
        conf = float(value)
    except (TypeError, ValueError):
        return None
    if 0.0 <= conf <= 1.0:
        return conf
    if 1.0 < conf <= 100.0:
        return conf / 100.0
    return None


def extract_relations_via_llm(text: str, conn: sqlite3.Connection = None,
                              endpoint: str = None, model: str = None) -> list:
    """Call the LLM and return validated (subj_id, pred, obj_id, etype, otype, conf).

    Bad replies degrade to [] — no exception escapes to the caller.
    """
    if not text or not str(text).strip():
        return []
    fact = str(text)[:_LLM_FACT_CHARS]
    vocab = _fact_entity_vocab(conn, fact)
    known_lines = "\n".join(f"- {eid}" for eid in sorted(set(vocab.values()))) or "(none)"
    prompt = (
        f"Fact:\n{fact}\n\nKnown entities (prefer these ids):\n{known_lines}\n"
    )
    try:
        raw = _llm_complete(prompt, endpoint=endpoint, model=model)
    except Exception as e:
        _llm_extract_log(f"LLM call failed ({e}); skipped")
        return []
    items = parse_llm_extract_payload(raw)
    out = []
    for item in items:
        if not isinstance(item, dict):
            _llm_extract_log("non-object tuple; skipped")
            continue
        pred = item.get("predicate")
        if not isinstance(pred, str) or not _LLM_PREDICATE_RE.match(pred.lower()):
            _llm_extract_log(f"invalid predicate {pred!r}; skipped")
            continue
        pred = pred.lower()
        if pred in _LLM_WEAK_PREDICATES:
            _llm_extract_log(f"weak predicate {pred}; skipped")
            continue
        subj = _resolve_llm_entity(item.get("subject"), vocab, fact)
        obj = _resolve_llm_entity(item.get("object"), vocab, fact)
        if not subj or not obj:
            _llm_extract_log("unresolvable subject/object; skipped")
            continue
        if subj == obj:
            _llm_extract_log("subject equals object; skipped")
            continue
        conf = _coerce_confidence(item.get("confidence"))
        if conf is None:
            _llm_extract_log("invalid confidence; skipped")
            continue
        subj_type = subj.split(":", 1)[0]
        obj_type = obj.split(":", 1)[0]
        out.append((subj, pred, obj, subj_type, obj_type, conf))
    return out


def llm_extract_index_fact(conn: sqlite3.Connection, fact_id: int, fact_text: str,
                           domain: str, session_uuid: str = None, agent: str = None,
                           timestamp: str = None, min_confidence: float = 0.5,
                           endpoint: str = None, model: str = None) -> int:
    """Write LLM-typed triples for one fact via add_triple(source=llm_extract).

    Explicit invocation only — kg_index_fact / upsert_fact must never call this.
    Returns the number of triples written. Malformed LLM output writes nothing.
    """
    relations = extract_relations_via_llm(
        fact_text, conn=conn, endpoint=endpoint, model=model)
    written = 0
    for subj_id, predicate, obj_id, subj_type, obj_type, conf in relations:
        if conf < min_confidence:
            continue
        upsert_entity(conn, subj_id, subj_id.split(":", 1)[1], subj_type, domain)
        upsert_entity(conn, obj_id, obj_id.split(":", 1)[1], obj_type, domain)
        if fact_id is not None:
            conn.execute(
                "INSERT OR IGNORE INTO fact_entities (fact_id, entity_id) VALUES (?, ?)",
                (fact_id, subj_id))
            conn.execute(
                "INSERT OR IGNORE INTO fact_entities (fact_id, entity_id) VALUES (?, ?)",
                (fact_id, obj_id))
        add_triple(conn, subj_id, predicate, obj_id,
                   valid_from=timestamp, confidence=conf,
                   source_session=session_uuid, source_agent=agent,
                   source_fact_id=fact_id, source="llm_extract")
        written += 1
    return written


def cmd_kg_llm_extract(args, conn: sqlite3.Connection):
    """Opt-in, cost-capped LLM relation extraction. Never runs on upsert."""
    p = argparse.ArgumentParser(prog="gaius kg llm-extract")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--fact-id", type=int, help="extract relations from one fact")
    src.add_argument("--batch", type=int, metavar="N",
                     help=f"extract from up to N facts not yet llm-tagged (cap {_LLM_EXTRACT_BATCH_CAP})")
    p.add_argument("--endpoint", default=None,
                   help="OpenAI-compatible endpoint (default: vllm_endpoint in config)")
    p.add_argument("--model", default=None, help="model name (default: config model)")
    p.add_argument("--min-confidence", type=float, default=0.5)
    p.add_argument("--dry-run", action="store_true", help="call the LLM but do not write")
    ns = p.parse_args(args)

    if ns.batch is not None and ns.batch <= 0:
        print("llm-extract: --batch must be > 0", file=sys.stderr)
        return 1

    facts = []
    if ns.fact_id is not None:
        row = conn.execute(
            "SELECT id, fact_text, domain, first_seen FROM facts "
            "WHERE id = ? AND tombstoned_at IS NULL",
            (ns.fact_id,),
        ).fetchone()
        if not row:
            print(f"llm-extract: fact {ns.fact_id} not found", file=sys.stderr)
            return 1
        facts.append(row)
    else:
        limit = min(ns.batch, _LLM_EXTRACT_BATCH_CAP)
        if ns.batch > _LLM_EXTRACT_BATCH_CAP:
            print(f"llm-extract: clamping --batch {ns.batch} to {_LLM_EXTRACT_BATCH_CAP}",
                  file=sys.stderr)
        facts = conn.execute(
            "SELECT f.id, f.fact_text, f.domain, f.first_seen FROM facts f "
            "WHERE f.tombstoned_at IS NULL AND NOT EXISTS ("
            "  SELECT 1 FROM triples t WHERE t.source_fact_id = f.id "
            "  AND t.source = ?) "
            "ORDER BY f.id DESC LIMIT ?",
            (LLM_EXTRACT_SOURCE, limit),
        ).fetchall()

    if not facts:
        print("llm-extract: no facts to process")
        return 0

    total = 0
    for row in facts:
        fid, text, domain, ts = row[0], row[1], row[2], row[3]
        if ns.dry_run:
            rels = extract_relations_via_llm(
                text, conn=conn, endpoint=ns.endpoint, model=ns.model)
            kept = [r for r in rels if r[5] >= ns.min_confidence]
            print(f"  fact {fid}: {len(kept)} triple(s) (dry-run)")
            for subj, pred, obj, _st, _ot, conf in kept:
                print(f"    {subj} —{pred}→ {obj} ({conf:.2f})")
            total += len(kept)
            continue
        n = llm_extract_index_fact(
            conn, fid, text, domain, timestamp=ts,
            min_confidence=ns.min_confidence,
            endpoint=ns.endpoint, model=ns.model)
        print(f"  fact {fid}: wrote {n} llm_extract triple(s)")
        total += n
    if not ns.dry_run:
        conn.commit()
    print(f"llm-extract: {total} triple(s) from {len(facts)} fact(s)")
    return 0


# Usage lines for the subcommands cmd_kg parses by hand (no argparse). Keyed by
# subcommand so the --help guard covers exactly these and nothing else.
_KG_SUBCOMMAND_USAGE = {
    "stats": "gaius kg stats",
    "query": "gaius kg query <entity-name-or-id>",
    "timeline": "gaius kg timeline <entity-name-or-id>",
    "index": "gaius kg index [--rebuild]   "
             "(--rebuild WIPES entities, triples and fact links, then re-indexes every fact)",
    "invalidate": "gaius kg invalidate <subject-id> <predicate> <object-id>",
}


def _kg_help_requested(rest) -> bool:
    """True if any token after the subcommand asks for help (-h / --help)."""
    return any(tok in ("-h", "--help") for tok in rest)


def cmd_kg(args):
    """Knowledge Graph operations: query, timeline, index, export-links, export-graph, invalidate, stats, llm-extract.

    Usage:
      gaius kg stats                          — overview of entities + triples
      gaius kg query <entity>                 — all triples for an entity
      gaius kg timeline <entity>              — chronological story of an entity
      gaius kg index [--rebuild]              — index un-indexed facts (--rebuild: wipe + full pass)
      gaius kg export-links [--dry-run]       — write derived Related-links into vault markdown
      gaius kg export-graph [--out DIR]       — entity notes with live triple wikilinks
      gaius kg invalidate <subj> <pred> <obj> — mark a triple as ended
      gaius kg llm-extract --fact-id ID       — opt-in LLM relation extraction (one fact)
      gaius kg llm-extract --batch N          — same, up to N untagged facts (cost-capped)
    """
    if not args or args[0] in ("-h", "--help"):
        print(cmd_kg.__doc__)
        return

    subcmd = args[0]

    # The hand-parsed subcommands below read argv positionally and treat any
    # unknown token as data, so `gaius kg index --help` used to RUN the indexer
    # and `gaius kg index --rebuild --help` would have wiped the graph first.
    # Answer help here, before anything opens the DB. The argparse-backed
    # subcommands (export-links, export-graph, llm-extract) already honour -h.
    if subcmd in _KG_SUBCOMMAND_USAGE and _kg_help_requested(args[1:]):
        print(f"Usage: {_KG_SUBCOMMAND_USAGE[subcmd]}")
        return

    if subcmd == "export-links":
        cmd_kg_export_links(args[1:])
        return
    if subcmd == "export-graph":
        cmd_kg_export_graph(args[1:])
        return

    conn = init_db()

    if subcmd == "stats":
        n_entities = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        n_triples = conn.execute("SELECT COUNT(*) FROM triples").fetchone()[0]
        n_active = conn.execute("SELECT COUNT(*) FROM triples WHERE valid_to IS NULL").fetchone()[0]
        n_fe = conn.execute("SELECT COUNT(*) FROM fact_entities").fetchone()[0]
        print(f"Knowledge Graph Statistics:")
        print(f"  Entities:       {n_entities}")
        print(f"  Triples:        {n_triples} ({n_active} active, {n_triples - n_active} ended)")
        print(f"  Fact links:     {n_fe} (fact ↔ entity memberships)")
        print()
        if n_entities > 0:
            print("  By entity type:")
            for row in conn.execute("SELECT type, COUNT(*) c FROM entities GROUP BY type ORDER BY c DESC"):
                print(f"    {row[0]:<15} {row[1]:>5}")
        if n_triples > 0:
            print("  By predicate:")
            for row in conn.execute("SELECT predicate, COUNT(*) c FROM triples GROUP BY predicate ORDER BY c DESC"):
                print(f"    {row[0]:<20} {row[1]:>5}")
            print("  Heaviest edges (co-occurrence weight):")
            for row in conn.execute(
                "SELECT subject, predicate, object, COALESCE(weight,1) w FROM triples "
                "WHERE valid_to IS NULL ORDER BY w DESC LIMIT 10"):
                print(f"    {row[3]:>4}x  {row[0]} —{row[1]}→ {row[2]}")

    elif subcmd == "query":
        if len(args) < 2:
            print("Usage: gaius kg query <entity-name-or-id>")
            return
        term = args[1].lower()
        # Search by name or id substring
        entities = conn.execute(
            "SELECT id, name, type, domain FROM entities WHERE id LIKE ? OR name LIKE ?",
            (f"%{term}%", f"%{term}%")
        ).fetchall()
        if not entities:
            print(f"No entities matching '{term}'")
            return
        for ent in entities:
            print(f"\n{BOLD}{ent[1]}{RESET} ({ent[2]}, domain: {ent[3] or '?'})")
            # Outgoing triples
            for t in conn.execute(
                "SELECT predicate, object, valid_from, valid_to, confidence FROM triples WHERE subject = ? ORDER BY valid_from",
                (ent[0],)
            ).fetchall():
                ended = f" → ended {t[3][:10]}" if t[3] else ""
                since = f" since {t[2][:10]}" if t[2] else ""
                print(f"  → {t[0]} {t[1]}{since}{ended}")
            # Incoming triples
            for t in conn.execute(
                "SELECT subject, predicate, valid_from, valid_to FROM triples WHERE object = ? ORDER BY valid_from",
                (ent[0],)
            ).fetchall():
                ended = f" → ended {t[3][:10]}" if t[3] else ""
                since = f" since {t[2][:10]}" if t[2] else ""
                print(f"  ← {t[0]} {t[1]}{since}{ended}")

    elif subcmd == "timeline":
        if len(args) < 2:
            print("Usage: gaius kg timeline <entity-name-or-id>")
            return
        term = args[1].lower()
        entities = conn.execute(
            "SELECT id, name, type FROM entities WHERE id LIKE ? OR name LIKE ?",
            (f"%{term}%", f"%{term}%")
        ).fetchall()
        if not entities:
            print(f"No entities matching '{term}'")
            return
        eid = entities[0][0]
        print(f"\nTimeline for {BOLD}{entities[0][1]}{RESET} ({entities[0][2]}):\n")
        events = conn.execute("""
            SELECT valid_from, predicate, object, valid_to, source_agent, 'out' as dir FROM triples WHERE subject = ?
            UNION ALL
            SELECT valid_from, predicate, subject, valid_to, source_agent, 'in' as dir FROM triples WHERE object = ?
            ORDER BY valid_from NULLS LAST
        """, (eid, eid)).fetchall()
        for ev in events:
            date = ev[0][:10] if ev[0] else "????"
            arrow = "→" if ev[5] == "out" else "←"
            ended = f" (ended {ev[3][:10]})" if ev[3] else ""
            agent = f" [{ev[4]}]" if ev[4] else ""
            print(f"  {date}  {arrow} {ev[1]} {ev[2]}{ended}{agent}")

    elif subcmd == "index":
        rebuild = "--rebuild" in args
        if rebuild:
            print("Rebuilding knowledge graph from scratch (entities, triples, fact links wiped)...")
            conn.execute("DELETE FROM triples")
            conn.execute("DELETE FROM entities")
            conn.execute("DELETE FROM fact_entities")
            conn.execute("UPDATE facts SET kg_indexed_at = NULL")
            conn.commit()
        print("Indexing knowledge graph from facts.db (un-indexed facts only)...")
        facts = conn.execute(
            "SELECT id, fact_text, domain, first_seen FROM facts "
            "WHERE tombstoned_at IS NULL AND kg_indexed_at IS NULL").fetchall()
        before_e = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        before_t = conn.execute("SELECT COUNT(*) FROM triples").fetchone()[0]
        capped_slots = 0
        capped_facts = 0
        for fact in facts:
            skipped = kg_index_fact(conn, fact[0], fact[1], fact[2], timestamp=fact[3])
            if skipped:
                capped_facts += 1
                capped_slots += skipped
        refresh_entity_domains(conn)
        conn.commit()
        after_e = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        after_t = conn.execute("SELECT COUNT(*) FROM triples").fetchone()[0]
        n_fe = conn.execute("SELECT COUNT(*) FROM fact_entities").fetchone()[0]
        print(f"Done. {len(facts)} facts indexed. Entities: {before_e} → {after_e} (+{after_e - before_e}). "
              f"Triples: {before_t} → {after_t} (+{after_t - before_t}). Fact links: {n_fe}.")
        if capped_facts:
            print(f"  Coverage note: {capped_facts} facts hit the {_MAX_COOCCUR_ENTITIES}-entity "
                  f"co-occurrence cap ({capped_slots} entity slots not paired).")
        # Invariant: every entity should be reachable from at least one fact
        orphans = conn.execute(
            "SELECT COUNT(*) FROM entities e WHERE NOT EXISTS "
            "(SELECT 1 FROM fact_entities fe WHERE fe.entity_id = e.id)").fetchone()[0]
        if orphans:
            print(f"  ⚠ invariant: {orphans} entities have no fact_entities link")

    elif subcmd == "invalidate":
        if len(args) < 4:
            print("Usage: gaius kg invalidate <subject-id> <predicate> <object-id>")
            return
        invalidate_triple(conn, args[1], args[2], args[3])
        print(f"✓ Invalidated: {args[1]} {args[2]} {args[3]}")

    elif subcmd == "llm-extract":
        return cmd_kg_llm_extract(args[1:], conn)

    else:
        print(f"Unknown kg subcommand: {subcmd}")
        print("Available: stats, query, timeline, index, export-links, export-graph, invalidate, llm-extract")


# ── export-links: materialize derived edges into the vault markdown ──────────
#
# The Obsidian graph draws edges only from links in the markdown itself, but the
# corpus's connective tissue lives in entity mentions. export-links derives
# related-note links from SHARED ENTITIES (IDF-weighted, so rare specific
# entities count more than ubiquitous ones) and writes a one-line, marker-
# delimited footer. Deterministic + idempotent: same files + patterns → same
# footers. Edges are evidence-derived, never invented.

# Directories whose files RECEIVE a Related footer. (Per-session log dirs are
# deliberately absent: their md files are append-only logs in subdirs — logs
# don't get links, same rule as handoffs/.)
_EXPORT_RECIPIENT_DIRS = ["feedback", "project", "troubleshooting", "reference", "user"]
# Directories whose files are link TARGETS only (hand-curated hubs / byte-gated
# domain files gain inbound edges without being rewritten).
_EXPORT_TARGET_ONLY_DIRS = ["domain", "specs"]
# Entity types that never count as link evidence between FILES (agent/skill
# names appear everywhere). Incident words are WEAK evidence: they support a
# link but can't establish one alone — "quorum loss" joins DRBD notes to etcd
# notes across unrelated subsystems (measured 30% spurious-link rate), yet
# "split-brain" between two MySQL-failover notes is exactly right when a
# concrete entity co-occurs. All types still live in the KG proper.
_EXPORT_LINK_TYPES_EXCLUDED = {"agent", "skill"}
_EXPORT_LINK_TYPES_WEAK = {"incident"}
# Never write into: INDEX.md (feedback/INDEX.md is injected at session start —
# every byte there costs every session), underscore-prefixed files, generated files.
_EXPORT_EXCLUDE_NAMES = {"INDEX.md", "MEMORY.md"}
_EXPORT_MAX_BYTES = 15000   # stay clear of the mnemosyne 16KB byte-warn gate
_EXPORT_MAX_DF = 0.20       # entities in >20% of files carry no link signal

_RELATED_BEGIN = "<!-- gaius:related begin -->"
_RELATED_END = "<!-- gaius:related end -->"
_RELATED_BLOCK_RE = re.compile(
    re.escape(_RELATED_BEGIN) + r".*?" + re.escape(_RELATED_END) + r"\n?",
    re.DOTALL)


def _is_generated_file(text: str) -> bool:
    head = text[:2000]
    return "AUTO-GENERATED" in head or "Do not edit" in head


def _vault_link_target(path: Path, root: Path, stem_counts: dict) -> str:
    """Wikilink target: bare stem when unique vault-wide, else vault-relative path."""
    if stem_counts.get(path.stem, 0) <= 1:
        return path.stem
    rel = path.relative_to(root)
    return str(rel.with_suffix(""))


def cmd_kg_export_links(args):
    """Derive related-note links from shared entities and write vault footers.

    Usage: gaius kg export-links [--root DIR] [--max-links N] [--min-shared N] [--dry-run]
    """
    p = argparse.ArgumentParser(prog="gaius kg export-links")
    p.add_argument("--root", default=None, help="vault root (default: memory_dir)")
    p.add_argument("--max-links", type=int, default=4)
    p.add_argument("--min-shared", type=int, default=2,
                   help="min shared entities for a link (1 rare entity also qualifies)")
    p.add_argument("--dry-run", action="store_true")
    ns = p.parse_args(args)

    root = Path(ns.root).expanduser() if ns.root else MEMORY_DIR
    if not root or not Path(root).is_dir():
        print(f"export-links: vault root not found ({root}) — set memory_dir or --root", file=sys.stderr)
        return
    root = Path(root).resolve()

    # Collect corpus files: recipients (get footers) + target-only (inbound edges only)
    recipients, targets_only = [], []
    for d in _EXPORT_RECIPIENT_DIRS:
        recipients.extend(sorted((root / d).glob("*.md")) if (root / d).is_dir() else [])
    for d in _EXPORT_TARGET_ONLY_DIRS:
        targets_only.extend(sorted((root / d).glob("*.md")) if (root / d).is_dir() else [])

    corpus = {}     # path → set(entity_id)
    texts = {}      # path → current text (recipients only)
    skipped_size, skipped_generated = [], []
    for path in recipients + targets_only:
        if path.name in _EXPORT_EXCLUDE_NAMES or path.name.startswith("_"):
            continue
        try:
            text = path.read_text()
        except Exception:
            continue
        is_recipient = path in set(recipients)
        if is_recipient and _is_generated_file(text):
            skipped_generated.append(path)
            continue
        if is_recipient and len(text.encode()) > _EXPORT_MAX_BYTES:
            skipped_size.append(path)
            # oversized files still act as link targets
        body = _RELATED_BLOCK_RE.sub("", text)  # never let our own footer feed extraction
        ents = {eid for eid, _n, etype in extract_entities(body)
                if etype not in _EXPORT_LINK_TYPES_EXCLUDED}
        if ents:
            corpus[path] = ents
        if is_recipient:
            texts[path] = text

    n_files = len(corpus)
    if n_files < 2:
        print("export-links: fewer than 2 files with entities — nothing to link")
        return

    # Entity → files inverted index; document-frequency filter
    entity_files = {}
    for path, ents in corpus.items():
        for e in ents:
            entity_files.setdefault(e, set()).add(path)
    max_df = max(2, int(n_files * _EXPORT_MAX_DF))
    idf = {e: math.log(n_files / len(files))
           for e, files in entity_files.items() if 1 < len(files) <= max_df}

    # Wikilink targets resolve by basename vault-wide; disambiguate collisions
    # (e.g. INDEX.md exists in several dirs) with vault-relative paths.
    stem_counts = {}
    for f in root.rglob("*.md"):
        if any(part in (".obsidian", ".git", ".venv", "__pycache__") for part in f.parts):
            continue
        stem_counts[f.stem] = stem_counts.get(f.stem, 0) + 1

    written, unchanged, no_links = [], [], []
    skipped_set = set(skipped_size)
    for path, text in sorted(texts.items()):
        if path in skipped_set:
            continue
        my_ents = {e for e in corpus.get(path, set()) if e in idf}
        scores = {}   # other_path → [score, shared_count, strong_shared_count]
        for e in my_ents:
            weak = e.split(":", 1)[0] in _EXPORT_LINK_TYPES_WEAK
            for other in entity_files[e]:
                if other == path:
                    continue
                s = scores.setdefault(other, [0.0, 0, 0])
                s[0] += idf[e]
                s[1] += 1
                if not weak:
                    s[2] += 1
        # Hub damping: a target dense with entities (domain hubs, overview
        # specs) matches everything cheaply — normalize by its entity count so
        # links prefer specifically-related notes over generic hubs. min_shared
        # is strict (no single-entity exception — one shared token as a file's
        # ONLY link measured worse than no link at all) and at least one shared
        # entity must be a strong type (weak incident words can't stand alone).
        candidates = [(other, s[0] / math.log2(2 + len(corpus.get(other, ()))))
                      for other, s in scores.items()
                      if s[1] >= ns.min_shared and s[2] >= 1]
        candidates.sort(key=lambda x: (-x[1], x[0].name))
        top = [c[0] for c in candidates[:ns.max_links]]

        if top:
            links = " · ".join(f"[[{_vault_link_target(t, root, stem_counts)}]]" for t in top)
            block = f"{_RELATED_BEGIN}\n**Related:** {links}\n{_RELATED_END}\n"
            if _RELATED_BEGIN in text:
                new_text = _RELATED_BLOCK_RE.sub(block, text)
            else:
                new_text = text.rstrip("\n") + "\n\n" + block
        else:
            no_links.append(path)
            new_text = _RELATED_BLOCK_RE.sub("", text) if _RELATED_BEGIN in text else text

        if new_text == text:
            unchanged.append(path)
            continue
        if ns.dry_run:
            targets = ", ".join(t.stem for t in top) if top else "(footer removed)"
            print(f"  would write {path.relative_to(root)}: {targets}")
            written.append(path)
            continue
        path.write_text(new_text)
        written.append(path)

    print(f"export-links: {len(written)} written, {len(unchanged)} unchanged, "
          f"{len(no_links)} without qualifying links, {len(skipped_size)} skipped (> {_EXPORT_MAX_BYTES}B), "
          f"{len(skipped_generated)} skipped (generated)")
    print(f"  corpus: {n_files} files ({len(recipients)} recipient-dir, {len(targets_only)} target-only); "
          f"scanned: {', '.join(d + '/' for d in _EXPORT_RECIPIENT_DIRS)} (recipients), "
          f"{', '.join(d + '/' for d in _EXPORT_TARGET_ONLY_DIRS)} (targets only); "
          f"every other dir skipped by design")
    if skipped_size:
        for path in skipped_size:
            print(f"  size-skipped: {path.relative_to(root)}")


# ── export-graph: entity notes with live triple-derived wikilinks ────────────
#
# Distinct from export-links (file-content co-occurrence). This command reads
# entities + triples from facts.db and writes one Markdown note per entity into
# a dedicated subdirectory (default: <memory_dir>/kg-graph/) so it does not
# collide with hand-authored vault files. Each note's body lists every LIVE
# triple (valid_to IS NULL) as an Obsidian [[wikilink]] to the other entity,
# annotated with the predicate and valid_from. Graphiti-style superseded
# triples (valid_to set by add_triple) are not live edges and must not appear
# as a wikilink — Obsidian's native graph then renders the typed KG.

_GRAPH_DIR_NAME = "kg-graph"
_GRAPH_EXPORT_MARKER = "gaius_export: graph"
_GRAPH_UNSAFE_STEM = re.compile(r'[\\/:*?"<>|#^\[\]]+')


def _graph_note_stem(name: str) -> str:
    """Filesystem- and Obsidian-safe note stem from an entity's canonical name."""
    stem = _GRAPH_UNSAFE_STEM.sub("-", (name or "").strip())
    stem = stem.strip(" .")
    return stem or "entity"


def _assign_entity_stems(entities: list) -> dict[str, str]:
    """Map entity id → unique note stem. Disambiguate duplicate names with type."""
    name_counts: dict[str, int] = {}
    for ent in entities:
        name_counts[ent["name"]] = name_counts.get(ent["name"], 0) + 1
    stems: dict[str, str] = {}
    used: set[str] = set()
    for ent in entities:
        base = _graph_note_stem(ent["name"])
        stem = f"{base} ({ent['type']})" if name_counts[ent["name"]] > 1 else base
        candidate = stem
        n = 2
        while candidate.lower() in used:
            candidate = f"{stem} {n}"
            n += 1
        used.add(candidate.lower())
        stems[ent["id"]] = candidate
    return stems


def _yaml_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _is_graph_export_note(text: str) -> bool:
    head = text[:800]
    return _GRAPH_EXPORT_MARKER in head


def _render_entity_note(ent, edges: list, stems: dict[str, str]) -> str:
    """Render one entity note: YAML frontmatter + live-triple wikilinks."""
    lines = [
        "---",
        _GRAPH_EXPORT_MARKER,
        f"type: {ent['type']}",
        f"entity_id: {_yaml_quote(ent['id'])}",
    ]
    domain = ent["domain"]
    if domain:
        lines.append(f"domain: {_yaml_quote(str(domain))}")
    lines += [
        "---",
        "",
        f"# {ent['name']}",
        "",
        "<!-- AUTO-GENERATED by gaius kg export-graph. Do not edit. -->",
        "",
    ]
    if edges:
        lines.append("## Relations")
        lines.append("")
        for predicate, other_id, valid_from, outgoing in edges:
            other_stem = stems.get(other_id) or _graph_note_stem(
                other_id.split(":", 1)[-1] if ":" in other_id else other_id)
            arrow = "→" if outgoing else "←"
            since = ""
            if valid_from:
                since = f" (since {valid_from[:10]})"
            # Live triple only: a real Obsidian [[wikilink]] to the OTHER entity.
            lines.append(f"- {arrow} **{predicate}** [[{other_stem}]]{since}")
        lines.append("")
    else:
        lines.append("_No live triples._")
        lines.append("")
    return "\n".join(lines)


def cmd_kg_export_graph(args):
    """Emit one Obsidian note per KG entity with live triple-derived wikilinks.

    Usage: gaius kg export-graph [--out DIR]

    Writes into --out (default: <memory_dir>/kg-graph). Does not modify
    export-links or existing hand-authored vault files. Only triples with
    valid_to IS NULL are rendered as wikilink edges.
    """
    p = argparse.ArgumentParser(prog="gaius kg export-graph")
    p.add_argument("--out", default=None,
                   help="directory for entity notes (default: <memory_dir>/kg-graph)")
    ns = p.parse_args(args)

    if ns.out:
        out = Path(ns.out).expanduser()
    elif MEMORY_DIR:
        out = Path(MEMORY_DIR) / _GRAPH_DIR_NAME
    else:
        print("export-graph: --out DIR required (memory_dir unset)", file=sys.stderr)
        return
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=True)

    conn = init_db()
    entities = conn.execute(
        "SELECT id, name, type, domain FROM entities ORDER BY type, name, id"
    ).fetchall()
    live = conn.execute(
        "SELECT subject, predicate, object, valid_from FROM triples "
        "WHERE valid_to IS NULL ORDER BY predicate, subject, object"
    ).fetchall()

    stems = _assign_entity_stems(entities)
    edges_by: dict[str, list] = {ent["id"]: [] for ent in entities}
    for row in live:
        subj, pred, obj, valid_from = row[0], row[1], row[2], row[3]
        if subj in edges_by:
            edges_by[subj].append((pred, obj, valid_from, True))
        if obj in edges_by:
            edges_by[obj].append((pred, subj, valid_from, False))

    written, unchanged, skipped = [], [], []
    keep_names: set[str] = set()
    for ent in entities:
        stem = stems[ent["id"]]
        fname = f"{stem}.md"
        path = out / fname
        if path.exists():
            try:
                existing = path.read_text()
            except OSError:
                skipped.append(path)
                continue
            if not _is_graph_export_note(existing):
                # Do not collide with a hand-authored file of the same name.
                fname = f"{stem}--{ent['type']}.md"
                path = out / fname
                if path.exists():
                    try:
                        existing2 = path.read_text()
                    except OSError:
                        skipped.append(path)
                        continue
                    if not _is_graph_export_note(existing2):
                        skipped.append(path)
                        continue
        text = _render_entity_note(ent, edges_by[ent["id"]], stems)
        keep_names.add(path.name)
        if path.exists() and path.read_text() == text:
            unchanged.append(path)
            continue
        path.write_text(text)
        written.append(path)

    removed = []
    for existing in sorted(out.glob("*.md")):
        if existing.name in keep_names:
            continue
        try:
            body = existing.read_text()
        except OSError:
            continue
        if _is_graph_export_note(body) or "gaius kg export-graph" in body[:2000]:
            existing.unlink()
            removed.append(existing)

    print(f"export-graph: {len(written)} written, {len(unchanged)} unchanged, "
          f"{len(entities)} entities, {len(live)} live triples"
          + (f", {len(removed)} stale notes removed" if removed else "")
          + (f", {len(skipped)} skipped (collision)" if skipped else ""))
    print(f"  out: {out}")
