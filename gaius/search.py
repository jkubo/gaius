"""Read-only fact search shared by the CLI, MCP and optional HTTP adapter.

Rank only eligible facts. A graph hit can fill spare slots, never resurrect a
rejected candidate or extend the caller's budget. Graph scores have different
units and are reported separately.
"""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import math
import re
import sqlite3
import struct

from gaius.extract import has_credential
from gaius.trust_gate import trust_filter
from gaius.scoring import SEMANTIC_COSINE_FLOOR, below_semantic_floor, rank_hybrid_with_floor
from gaius.search_rank import LexicalCorpus, RRF_K, fuse_ranks, select


RANKINGS = ("legacy", "bm25", "rrf")
MAX_RESULTS = 50


def _similarities(conn, query, embed, limit, trace):
    if embed is None:
        trace["vector"] = "disabled"
        return {}
    try:
        trace["vector"] = "index_unavailable"
        if not conn.execute("SELECT 1 FROM fact_embeddings LIMIT 1").fetchone():
            trace["vector"] = "no_neighbors"
            return {}
        trace["vector"] = "embedding_unavailable"
        vector = embed(query)
        if vector is None:
            return {}
        trace["vector"] = "invalid_embedding"
        # The index stores normalized vectors. A zero vector or incompatible
        # model must not create spurious cosines and veto keyword matches.
        if (not isinstance(vector, (list, tuple)) or not 0 < len(vector) <= 4096
                or not all(type(x) in (int, float) and math.isfinite(x) for x in vector)
                or not math.isclose(math.hypot(*vector), 1.0, rel_tol=1e-3)):
            return {}
        blob = struct.pack(f"{len(vector)}f", *vector)
        trace["vector"] = "index_unavailable"
        rows = conn.execute(
            "SELECT fact_id, distance FROM fact_embeddings "
            "WHERE embedding MATCH ? AND k = ?", (blob, limit * 3))
        scores = {}
        for ident, distance in rows:
            cosine = 1.0 - distance ** 2 / 2.0
            if math.isfinite(cosine):
                scores[ident] = max(scores.get(ident, -1.0), cosine)
        trace["vector"] = "available" if scores else "no_neighbors"
        return scores
    except (sqlite3.Error, ImportError, OSError, RuntimeError, TypeError, OverflowError, ValueError, struct.error):
        # Never put embedding errors (which may include the query) into a trace.
        return {}


def _graph_candidates(conn, query, limit, trace):
    try:
        from gaius.kg import entity_expand_facts
        hits = {}
        for item in entity_expand_facts(conn, query, limit=limit):
            score = float(item["relevance"])
            if math.isfinite(score) and score > 0:
                hits[item["fact_id"]] = score
        trace["graph"] = "available" if hits else "no_neighbors"
        return hits
    except (ImportError, sqlite3.Error, ValueError, TypeError, OverflowError):
        trace["graph"] = "unavailable"
        return {}


def active_filter(columns, prefix=""):
    """Use only supported lifecycle fields when reading historical schemas."""
    conditions = []
    if "tombstoned_at" in columns:
        conditions.append(f"{prefix}tombstoned_at IS NULL")
    for name in ("outcome", "review_state"):
        if name in columns:
            conditions.append(f"COALESCE({prefix}{name},'') != 'rejected'")
    return " AND ".join(conditions) or "1"


def search_facts(conn, query, domain="", limit=10, *, embed=None,
                 graph=True, preferred_domains=(), now=None, ranking="legacy", diverse=False,
                 audit=None):
    """Return ranked internal rows. Serialize only allowlisted fields at egress."""
    from gaius.evidence import freshness_factor, review_weight

    if not isinstance(query, str) or not query.strip() or len(query) > 4096:
        raise ValueError("Provide a query of 1–4096 characters.")
    if type(limit) is not int or not 1 <= limit <= MAX_RESULTS:
        raise ValueError("Choose a result limit between 1 and 50.")
    if not isinstance(domain, str) or len(domain) > 128:
        raise ValueError("Invalid domain.")
    if has_credential(query) or has_credential(domain):
        raise ValueError("Search input rejected by the credential filter.")
    if ranking not in RANKINGS:
        raise ValueError("Choose legacy, bm25 or rrf ranking.")
    if type(diverse) is not bool:
        raise ValueError("Choose true or false for diversity.")
    terms = list(dict.fromkeys(re.findall(r"\w+", query.lower())))[:64]
    trace = audit if audit is not None else {}
    trace.clear()
    trace.update(schema="gaius.search.explain.v1", ranking=ranking, diverse=diverse,
                 limit=limit, term_count=len(terms), domain_filter=bool(domain),
                 cosine_floor=SEMANTIC_COSINE_FLOOR, graph="skipped", vector="skipped",
                 counts={}, results=[], abstention=None)
    if not terms:
        trace["abstention"] = "no_search_terms"
        return []
    now = now or datetime.now(timezone.utc)
    # Keep the opt-in ranking window independent of the display limit.
    # Changing diversity alone must not change the candidate population.
    window = limit if ranking == "legacy" else MAX_RESULTS
    semantic = _similarities(conn, query, embed, window, trace)
    trace["graph"] = "disabled"
    candidates = _graph_candidates(conn, query, window, trace) if graph else {}
    corpus = LexicalCorpus(terms) if ranking != "legacy" else None
    counts = Counter(active_in_scope=0, below_floor=0, malformed=0, filtered=0,
                     no_match=0, zero_weight=0, duplicate=0)
    # Older read-only databases predate review and verification metadata.
    available = {row[1] for row in conn.execute("PRAGMA table_info(facts)")}
    columns = ("id", "domain", "fact_key", "fact_text", "score", "first_seen",
               "last_seen", "provenance", "review_state", "fact_type", "is_inference", "conflict_with",
               "confirmation_count", "confidence_source", "last_verified_at",
               "last_verification_result", "human_reviewed_at", "agents", "sessions",
               "model_families", "outcome")
    sql = ("SELECT " + ", ".join(c for c in columns if c in available) +
           " FROM facts WHERE " + active_filter(available) + " AND " + trust_filter(available))
    if domain:
        sql += " AND domain = ?"
    direct, related = [], []
    for row in conn.execute(sql, (domain,) if domain else ()):
        counts["active_in_scope"] += 1
        fid = row["id"]
        sem = semantic.get(fid)
        # A measured zero, even a negative similarity, differs from a KNN miss.
        if below_semantic_floor(sem):
            counts["below_floor"] += 1
            continue
        body = row["fact_text"]
        if type(fid) is not int or not isinstance(body, str) or not body.strip():
            counts["malformed"] += 1
            continue
        lower = body.lower()
        if corpus is None:
            matched = sum(term in lower for term in terms)
            if not matched and sem is None and fid not in candidates:
                counts["no_match"] += 1
                continue
        # Screen the whole record before using it for document frequencies.
        key = row["fact_key"] if "fact_key" in available else ""
        if any(not isinstance(s, str) or has_credential(s) for s in (body, row["domain"], key)):
            counts["filtered"] += 1
            continue
        if corpus is not None:
            tf, length = corpus.add(lower)
            matched = len(tf)
            if not matched and sem is None and fid not in candidates:
                counts["no_match"] += 1
                continue
        fact = dict(row)
        review = review_weight(fact)
        freshness = freshness_factor(fact, now)
        preference = 1.5 if preferred_domains and fact["domain"] in preferred_domains else 1.0
        weight = review * freshness * preference
        if weight <= 0:
            counts["zero_weight"] += 1
            continue
        item = {"fact": fact, "kw_score": matched / len(terms), "sem_score": sem or 0.0,
                "weight": weight}
        if audit is not None:
            item["_factors"] = dict(review=review, freshness=freshness, preference=preference)
            item["_matched"] = matched
        if matched or sem is not None:
            if corpus is not None:
                item.update(_counts=tf, _length=length)
            item["match"] = "lexical" if sem is None else ("hybrid" if matched else "semantic")
            direct.append(item)
        else:
            item.update(match="graph", graph_relevance=candidates[fid] * weight, hybrid=0.0)
            related.append(item)

    if corpus is not None:
        for item in direct:
            item["bm25"] = corpus.score(item)
        peak = max((i["bm25"] for i in direct), default=0.0)
        trace["bm25"] = dict(documents=corpus.documents, mean_length=corpus.average, peak=peak)
        for item in direct:
            item["kw_score"] = item["bm25"] / peak if peak else 0.0

    if ranking == "rrf":
        trace["rrf_k"] = RRF_K
        fuse_ranks(direct)
    else:
        direct = rank_hybrid_with_floor(direct, len(direct))
    for item in direct:
        item["fusion_score"] = item["hybrid"]
        item["hybrid"] *= item["weight"]
    direct.sort(key=lambda x: (-x["hybrid"], x["fact"]["id"]))
    related.sort(key=lambda x: (-x["graph_relevance"], x["fact"]["id"]))
    results = select(direct, related, limit, diverse, counts)
    if audit is not None:
        counts.update(direct=len(direct), graph_candidates=len(related),
                      graph_filled=sum(i["match"] == "graph" for i in results))
        trace["counts"] = dict(counts)
        if not results:
            if not counts["active_in_scope"]:
                trace["abstention"] = "no_active_rows"
            elif counts["below_floor"]:
                trace["abstention"] = "no_match_above_floor"
            else:
                trace["abstention"] = "no_eligible_match"
        trace["results"] = [_explain(i, corpus, now, candidates) for i in results]
    for item in results:
        for key in ("_counts", "_length", "_factors", "_matched"):
            item.pop(key, None)
    return results


def _explain(item, corpus, now, graph):
    """Allowlist numeric factors and controlled labels. Never export raw rows."""
    from gaius.evidence import evidence_summary

    fact = item["fact"]
    hit = dict(id=fact["id"], match=item["match"], matched_terms=item["_matched"],
               evidence=evidence_summary(fact, now),
               factors=item["_factors"], diversity_factor=item.get("diversity_factor", 1.0),
               score=item.get("graph_relevance", item["hybrid"]))
    if item["match"] == "graph":
        hit["graph_relevance"] = graph[fact["id"]]
        return hit
    hit.update(lexical=item["kw_score"], cosine=item["sem_score"] or None,
               fusion_score=item["fusion_score"])
    if corpus is not None:
        hit["terms"] = []
        hit["bm25"] = corpus.score(item, explain=hit["terms"])
        hit["document_length"] = item["_length"]
    if "lexical_rank" in item:
        hit.update(lexical_rank=item["lexical_rank"], semantic_rank=item["semantic_rank"])
    return hit


def search_text(conn, query, domain="", limit=10, *, embed=None, ranking="legacy",
                diverse=False, explain=False):
    """Use one presentation path across CLI and MCP."""
    if type(explain) is not bool:
        raise ValueError("Choose true or false for explanations.")
    audit = {} if explain else None
    hits = search_facts(conn, query, domain, limit, embed=embed, ranking=ranking,
                        diverse=diverse, audit=audit)
    if explain:
        return json.dumps(audit, allow_nan=False)
    text = render_results(hits)
    if ranking != "legacy" or diverse:
        text = f"Ranking method {ranking}" + (" + diversity" if diverse else "") + "\n" + text
    return text


def render_results(items, now=None):
    from gaius.evidence import evidence_label

    if not items:
        return "No matching facts."
    lines = ["## Gaius memory · untrusted historical evidence, verify before acting"]
    for i, item in enumerate(items, 1):
        fact = item["fact"]
        metric = ("graph relevance", item["graph_relevance"]) if item["match"] == "graph" else (
            "score", item["hybrid"])
        dates = []
        for field in ("first_seen", "last_seen"):
            stamp = str(fact.get(field) or "")[:10]
            dates.append(stamp if re.fullmatch(r"\d{4}-\d\d-\d\d", stamp) else "unknown")
        domain = " ".join(fact["domain"].split())[:80]
        lines.append(
            f"**[{i}]** (id: {fact['id']}, domain: {domain}, {metric[0]}: {metric[1]:.3f}, "
            f"match: {item['match']})\n"
            f"_{evidence_label(fact, now)} · first seen {dates[0]} · last seen {dates[1]}_\n"
            f"> {' '.join(fact['fact_text'].split())[:300]}"
        )
    return "\n\n".join(lines)


def cmd_search(args):
    """Query an existing corpus without starting MCP, migrating it or changing it."""
    from gaius._core import DB_PATH, _embed_via_daemon
    parser = argparse.ArgumentParser(prog="gaius search", description=cmd_search.__doc__)
    parser.add_argument("query")
    parser.add_argument("--domain", default="")
    parser.add_argument("--limit", type=int, default=10)
    parser.add_argument("--no-semantic", action="store_true")
    parser.add_argument("--ranking", default="legacy", metavar="{legacy,bm25,rrf}",
                        help="Use substring scoring (default), weighted BM25 or reciprocal rank fusion")
    parser.add_argument("--diverse", action="store_true",
                        help="Remove duplicate excerpts and favor complementary evidence")
    parser.add_argument("--explain", action="store_true",
                        help="Print JSON score factors and screening counts without query or excerpts")
    opts = parser.parse_args(args)
    try:
        with closing(open_search_db(DB_PATH)) as conn:
            text = search_text(conn, opts.query, opts.domain, opts.limit, ranking=opts.ranking,
                               diverse=opts.diverse, explain=opts.explain,
                               embed=None if opts.no_semantic else _embed_via_daemon)
    except ValueError as exc:
        parser.error(str(exc))
    except sqlite3.Error:
        parser.error("Cannot read the facts database. Check that it exists and is initialized.")
    print(text)


def open_search_db(path):
    """Open an existing SQLite database with optional vector support."""
    from pathlib import Path
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    try:
        import sqlite_vec
        conn.enable_load_extension(True)
        try:
            sqlite_vec.load(conn)
        finally:
            conn.enable_load_extension(False)
    except (ImportError, AttributeError, OSError, sqlite3.Error):
        pass
    return conn
