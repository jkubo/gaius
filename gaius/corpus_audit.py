"""gaius.corpus_audit — read-only corpus integrity + retrieval-augmented routing.

Repetition/prune candidates, self-poison audit signals, corpus content search,
and ``route_suggest`` (keyword router + corpus + win-rates). Read-only analytics
surface over facts.db. Provides the ``corpus-audit`` and ``route-suggest`` commands.

Facade convention (see ARCHITECTURE.md): shared helpers imported from gaius._core
at top; _core re-imports this module's public symbols before the COMMANDS dict.
"""
import argparse
import json
import os
import re
import sqlite3
from collections import Counter

# imports from gaius._core (shared hub) — circular-by-design, see ARCHITECTURE.md
from gaius._core import DB_PATH, route_domains


# READ-ONLY BY DEFAULT. Surfaces the risk the operator named: facts corroborated by REPETITION
# but never outcome- or human-verified, plus contradiction clusters (same fact_key, divergent
# live facts). This is the shadow half of outcome-grounding. The default audit MUTATES NOTHING;
# a DEMOTE-ONLY enforcement pass (reclassify review_state 'auto'→'pending', reversible) is
# available ONLY behind the CORPUS_AUDIT_ENFORCE gate (see enforce_demote / cmd_corpus_audit).

REPETITION_THRESHOLD = 2  # confirmation_count at/above which a fact is "rewarded by repetition"

# Contradiction-cluster enforcement bar — strictly HIGHER than REPETITION_THRESHOLD (2): a
# contradiction cluster (same fact_key, >1 live rows) is only enforced when some member is
# reinforced (confirmation_count >= this). Avoids churning one-off divergences; only demotes
# losers inside conflicts that have actually been repeated.
CONTRADICTION_ENFORCE_MIN_CC = 3


def _audit_rows(conn, samples=False):
    """Project only evidence fields, including those available in older corpora."""
    from gaius.evidence import verification_status
    cols = {c[1] for c in conn.execute("PRAGMA table_info(facts)")}
    fields = ["confirmation_count", "confidence_source", "review_state", "first_seen",
              "last_verified_at", "last_verification_result", "conflict_with"]
    tail = ""
    if samples:
        fields += ["id", "domain", "fact_text", "score"]
        tail = " AND confirmation_count >= ? ORDER BY confirmation_count DESC, COALESCE(score,0) DESC"
    fields = [name for name in fields if name in cols]
    rows = conn.execute(f"SELECT {', '.join(fields)} FROM facts f WHERE {_routing_eligible(conn)}" + tail,
                        (REPETITION_THRESHOLD,) if samples else ())
    for values in rows:
        row = dict(zip(fields, values))
        passed = verification_status(row) in ("passed", "human-checked")
        conflict = bool(row.get("conflict_with")) or row.get("confidence_source") == "contradiction"
        human = row.get("confidence_source") == "human"
        yield row, human, passed and not conflict, conflict


def repetition_candidates(conn: sqlite3.Connection, limit: int = 20) -> list:
    """List unverified repetitions, keeping legacy human endorsements protected."""
    from gaius.extract import has_credential
    candidates = []
    if limit <= 0:
        return candidates
    for row, human, verified, _ in _audit_rows(conn, samples=True):
        if human or verified:
            continue
        text, domain = row["fact_text"] or "", row["domain"] or ""
        if has_credential(text) or has_credential(domain):
            continue
        candidates.append({"id": row["id"], "domain": domain,
                           "confirmation_count": row["confirmation_count"],
                           "score": row["score"] or 0, "text": text[:140]})
        if len(candidates) >= limit:
            break
    return candidates


def enforce_demote(conn: sqlite3.Connection,
                   contradiction_min_cc: int = CONTRADICTION_ENFORCE_MIN_CC) -> dict:
    """DEMOTE-ONLY enforcement — the machine substitute for the dead human review verb.

    Reclassifies FLAGGED facts review_state 'auto' → 'pending' so the ranker's 0.6x pending
    penalty demotes them at inject time. This is the only lever that actually works: the
    `score` column feeds the ranker as a BOOST (only when > 0.35) and cannot demote, so a
    low-score write is inert; reclassifying to 'pending' reuses the real demote path.

    Guarantees (see HARD CONSTRAINTS in the confidence-review spec):
      • DEMOTE-ONLY — never tombstones, never DELETEs.
      • Touches ONLY review_state — confidence_source is left untouched, so the
        'human' trust anchor (corpus_audit's `!= 'human'`) is never machine-forged.
      • Reversible — an operator flips review_state back to 'auto' to undo.
      • Idempotent — only 'auto' rows are eligible, so re-runs are no-ops.

    Requires a WRITABLE conn; callers gate this behind CORPUS_AUDIT_ENFORCE (default-off).
    Returns {"repetition_demoted": N, "contradiction_demoted": M}.
    """
    from gaius.evidence import verification_status

    # Pre-verification schemas still contain legacy human endorsements. A
    # machine demotion may never erase them. An outcome label on its own (for
    # example, "refuted" or "open_question") is not a successful check.
    def protected(row):
        return (row["confidence_source"] == "human"
                or verification_status(row) in ("passed", "human-checked"))

    active = ("tombstoned_at IS NULL AND COALESCE(outcome, '') != 'rejected' "
              "AND COALESCE(review_state, '') != 'rejected'")
    fields = ("id", "review_state", "confidence_source", "confirmation_count", "score",
              "first_seen", "last_verified_at", "last_verification_result")
    columns = {r[1] for r in conn.execute("PRAGMA table_info(facts)")}
    select = "SELECT " + ", ".join(k for k in fields if k in columns) + " FROM facts "
    reader = conn.cursor()
    reader.row_factory = sqlite3.Row

    # One writer transaction protects concurrent human decisions. The raw
    # count is a trigger for investigating repetition, never positive proof.
    with conn:
        if not conn.in_transaction:
            conn.execute("BEGIN IMMEDIATE")
        repeated = [
            (row["id"],) for row in reader.execute(
                select + f"WHERE {active} AND review_state='auto' AND confirmation_count >= ?",
                (REPETITION_THRESHOLD,))
            if not protected(row)
        ]
        demote = "UPDATE facts SET review_state='pending' WHERE id=? AND review_state='auto'"
        conn.executemany(demote, repeated)

        # The second tier only exists on old databases with duplicate keys.
        # A protected row wins, then historical score and ID break ties.
        conflicts = []
        for (key,) in conn.execute(
                f"SELECT fact_key FROM facts WHERE {active} GROUP BY fact_key "
                "HAVING COUNT(*) > 1 AND MAX(confirmation_count) >= ?", (contradiction_min_cc,)):
            rows = reader.execute(select + f"WHERE {active} AND fact_key IS ?", (key,)).fetchall()
            winner = max(rows, key=lambda r: (protected(r), r["score"] or 0, r["id"]))
            conflicts.extend((r["id"],) for r in rows
                             if r != winner and r["review_state"] == "auto" and not protected(r))
        conn.executemany(demote, conflicts)
    return {"repetition_demoted": len(repeated), "contradiction_demoted": len(conflicts)}


def enforce_training_excluded(conn: sqlite3.Connection) -> dict:
    """One-directional training_excluded writer.

    Sets training_excluded=1 on facts already marked superseded by the four
    existing signals (tombstone, rejected review, contradiction source,
    conflict_with). Never clears the flag to 0. Idempotent: already-flagged
    rows are skipped. Requires a WRITABLE conn; callers gate this behind
    CORPUS_AUDIT_ENFORCE (default-off).
    Returns {"training_excluded": N} newly flagged rows.
    """
    cur = conn.execute(
        "UPDATE facts SET training_excluded=1 "
        "WHERE COALESCE(training_excluded, 0)=0 AND ("
        "(tombstoned_at IS NOT NULL AND tombstoned_at!='') "
        "OR review_state='rejected' "
        "OR confidence_source='contradiction' "
        "OR (conflict_with IS NOT NULL AND conflict_with!='') "
        ")"
    )
    n = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    conn.commit()
    return {"training_excluded": n}


def corpus_audit_stats(conn: sqlite3.Connection) -> dict:
    """Compute read-only corpus integrity signals over the facts table. Never writes."""
    def scalar(q, *a):
        row = conn.execute(q, a).fetchone()
        return (row[0] if row and row[0] is not None else 0)

    live = _routing_eligible(conn)
    reject = "outcome='rejected'"
    if any(c[1] == "review_state" for c in conn.execute("PRAGMA table_info(facts)")):
        reject += " OR review_state='rejected'"
    groups = (f"SELECT COUNT(*) c FROM facts f WHERE {live} AND fact_key IS NOT NULL "
              "GROUP BY fact_key HAVING COUNT(*) > 1")
    stats = {
        "live_facts": 0,
        # Backward-compatible field names. Human attribution and dated checks
        # are separate dimensions. Historical outcome strings are neither.
        "human_verified": 0, "outcome_verified": 0, "repetition_unverified": 0,
        "rejected": scalar(f"SELECT COUNT(*) FROM facts WHERE {reject}"),
        "contradiction_keys": scalar(f"SELECT COUNT(*) FROM ({groups})"),
        "contradiction_facts": scalar(f"SELECT COALESCE(SUM(c),0) FROM ({groups})"),
        "conflict_flagged": 0,
    }
    for row, human, checked, conflict in _audit_rows(conn):
        stats["live_facts"] += 1
        stats["human_verified"] += human
        stats["outcome_verified"] += checked
        stats["conflict_flagged"] += conflict
        if not human and not checked and (row["confirmation_count"] or 0) >= REPETITION_THRESHOLD:
            stats["repetition_unverified"] += 1
    # Outcome cross-ref, only if task_outcomes exists (avoids a write on a read-only conn).
    has_to = scalar("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='task_outcomes'")
    if has_to:
        stats["task_outcomes"] = scalar("SELECT COUNT(*) FROM task_outcomes")
        rows = conn.execute(
            "SELECT COALESCE(scope,''), COUNT(*), COALESCE(SUM(success),0) "
            "FROM task_outcomes GROUP BY scope ORDER BY scope").fetchall()
        stats["outcome_by_scope"] = [
            {"scope": s, "total": t, "success": su, "rate": (su / t if t else 0.0)}
            for s, t, su in rows
        ]
    return stats


def cmd_corpus_audit(args):
    """Corpus integrity / self-poison audit — READ-ONLY by default (Phase 2, mutates nothing).

    Surfaces facts rewarded by repetition but never outcome/human-verified, contradiction
    clusters, and (with --candidates N) the prune candidates an enforcement pass would demote.
    With --enforce (or env CORPUS_AUDIT_ENFORCE) it also runs a DEMOTE-ONLY pass that
    reclassifies flagged 'auto' facts → 'pending' (reversible; confidence_source untouched)
    and a one-directional training_excluded writer on the four existing supersession signals.
    Usage: gaius corpus-audit [--json] [--samples N] [--candidates N] [--enforce]
    """
    p = argparse.ArgumentParser(prog="gaius corpus-audit")
    p.add_argument("--json", action="store_true")
    p.add_argument("--samples", type=int, default=5)
    p.add_argument("--candidates", type=int, default=0,
                   help="list the top-N repetition-only prune candidates (read-only)")
    p.add_argument("--enforce", action="store_true",
                   help="DEMOTE-ONLY: reclassify flagged 'auto' facts → 'pending'; also set "
                        "training_excluded=1 on superseded rows (also via env "
                        "CORPUS_AUDIT_ENFORCE). Reversible demote; one-way exclude; default-off.")
    ns = p.parse_args(args)

    # ENFORCE MODE (flag-gated, DEFAULT-OFF): env CORPUS_AUDIT_ENFORCE or --enforce. DEMOTE-ONLY
    # plus one-directional training_excluded on a WRITABLE conn, THEN fall through to the
    # (unchanged) read-only audit so the printed stats reflect the post-enforce state. When
    # disabled this whole block is skipped and enforce_result stays None → byte-identical output.
    enforce_result = None
    if ns.enforce or os.environ.get("CORPUS_AUDIT_ENFORCE"):
        wconn = sqlite3.connect(str(DB_PATH))
        enforce_result = enforce_demote(wconn)
        wconn.close()
        xconn = sqlite3.connect(str(DB_PATH))
        enforce_result.update(enforce_training_excluded(xconn))
        xconn.close()

    # READ-ONLY connection — the default audit MUST NOT mutate the corpus (enforced at the SQLite layer).
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    stats = corpus_audit_stats(conn)
    samples = conn.execute(
        f"SELECT fact_key, COUNT(*) c FROM facts f WHERE {_routing_eligible(conn)} AND fact_key IS NOT NULL "
        "GROUP BY fact_key HAVING c > 1 ORDER BY c DESC LIMIT ?", (ns.samples,)).fetchall()
    cands = repetition_candidates(conn, ns.candidates) if ns.candidates > 0 else []

    if ns.json:
        payload = {**stats,
                   "contradiction_samples": [{"fact_key": k, "count": c} for k, c in samples],
                   "repetition_candidates": cands}
        if enforce_result is not None:
            payload["enforce"] = enforce_result
        print(json.dumps(payload, indent=2))
        return

    live = stats["live_facts"] or 1
    pct = lambda n: f"{n / live * 100:.1f}%"
    print("\nCORPUS AUDIT (read-only shadow — Phase 2, mutates nothing)")
    print(f"  live facts:           {stats['live_facts']}")
    print(f"  human-attributed:     {stats['human_verified']} ({pct(stats['human_verified'])})")
    print(f"  dated check passed:   {stats['outcome_verified']} ({pct(stats['outcome_verified'])})")
    print(f"  ⚠ repetition-only:    {stats['repetition_unverified']} ({pct(stats['repetition_unverified'])})  — no human attribution or uncontested dated check")
    print(f"  ⚠ contradiction:      {stats['contradiction_keys']} keys / {stats['contradiction_facts']} facts (same fact_key, divergent)")
    print(f"  conflict-flagged:     {stats['conflict_flagged']}")
    if "task_outcomes" in stats:
        print(f"  task_outcomes:        {stats['task_outcomes']}")
    if samples:
        print("  top contradiction keys:")
        for k, c in samples:
            print(f"    {c}x  {k}")
    if cands:
        print(f"  repetition-only prune candidates (top {len(cands)}, operator-gated to enforce):")
        for c in cands:
            print(f"    [{c['id']}] cc={c['confirmation_count']} {c['domain']}: {c['text']}")
    if enforce_result is not None:
        print(f"  ⚑ ENFORCE (demote-only, review_state auto→pending; reversible):")
        print(f"      repetition-only demoted:     {enforce_result['repetition_demoted']}")
        print(f"      contradiction-loser demoted: {enforce_result['contradiction_demoted']}  "
              f"(cluster max cc ≥ {CONTRADICTION_ENFORCE_MIN_CC})")
        print(f"      training_excluded set:       {enforce_result['training_excluded']}")
    print()


# --- Phase 3: gaius-grounded router (retrieval-augmented, read-only) ---
# Augments the keyword router (route_domains) with the ACTUAL corpus facts behind each domain
# + task_outcomes win-rates, so a route is grounded in own history and TRANSPARENT (returns the
# supporting facts) — vs Fugu's trained black box. Crucially flags how many supporting facts are
# UNVERIFIED (repetition-only), tying routing to the Phase 2 self-poison signal. Read-only;
# mutates nothing. The orchestrator adopting this for real routing is a later, flag-gated step.

def _routing_eligible(conn):
    from gaius.search import active_filter
    return active_filter({c[1] for c in conn.execute("PRAGMA table_info(facts)")}, "f.")


def _routing_facts(conn, where, params, limit):
    """Same screening for text matches, KG links and last-resort domain facts."""
    from gaius.evidence import evidence_summary
    from gaius.extract import has_credential

    if limit <= 0:
        return []
    rows = conn.execute(
        f"SELECT f.* FROM facts f WHERE {_routing_eligible(conn)} AND ({where}) "
        "ORDER BY COALESCE(f.score,0) DESC, f.id", params)
    fields = [c[0] for c in rows.description]
    results = []
    for values in rows:
        row = dict(zip(fields, values))
        text = row["fact_text"]
        if not text or has_credential(text) or has_credential(row["domain"] or ""):
            continue
        evidence = evidence_summary(row)
        # An arbitrary nonempty outcome (e.g. error) is not a verification.
        verified = evidence["verification"] in ("passed", "human-checked")
        results.append({
            "id": row["id"], "domain": row["domain"], "text": text[:160],
            "confirmation_count": row["confirmation_count"], "score": row["score"] or 0,
            "verified": verified and not evidence["conflict"],
            "evidence": evidence,
        })
        if len(results) >= limit:
            break
    return results


def _corpus_domain_search(conn: sqlite3.Connection, query: str, limit: int = 8):
    """Cheap corpus-CONTENT retrieval signal: live facts whose text contains query terms,
    grouped by domain. BM25-lite over the corpus itself (not the hardcoded keyword map), so
    routing reflects what the corpus actually knows — covering the keyword router's blind spots.
    Read-only. Returns (domains_ranked, facts)."""
    terms = re.findall(r"[a-z0-9-]{4,}", query.lower())[:10]
    if not terms:
        return [], []
    where = " OR ".join(["LOWER(fact_text) LIKE ?"] * len(terms))
    facts = _routing_facts(conn, where, [f"%{t}%" for t in terms], limit)
    ranked = [d for d, _ in Counter(r["domain"] for r in facts).most_common()]
    return ranked, facts


def _entity_domain_votes(conn: sqlite3.Connection, query: str, limit: int = 5):
    """Entity-grounded routing signal: extract KG entities from the query, then vote
    domains by how many live facts mention those entities (fact_entities join).
    More precise than substring LIKE — 'drbd' votes storage because the corpus's
    drbd facts live there, not because a keyword map says so. Read-only.
    Returns ([], []) when fact_entities is absent/empty (pre-Gap-13 DBs)."""
    has_fe = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='fact_entities'").fetchone()[0]
    if not has_fe:
        return [], []
    from gaius.kg import extract_entities  # lazy: avoids import-order coupling
    ents = extract_entities(query)
    if not ents:
        return [], []
    ids = [e[0] for e in ents]
    ph = ",".join("?" * len(ids))
    rows = conn.execute(
        "SELECT f.domain, COUNT(DISTINCT f.id) c FROM fact_entities fe JOIN facts f ON f.id = fe.fact_id "
        f"WHERE fe.entity_id IN ({ph}) AND {_routing_eligible(conn)} AND f.domain != 'general' "
        "GROUP BY f.domain ORDER BY c DESC LIMIT ?", ids + [limit]).fetchall()
    return [{"domain": r[0], "fact_count": r[1]} for r in rows], ids


def route_suggest(conn: sqlite3.Connection, query: str, hint: str = None, max_facts: int = 5) -> dict:
    """Retrieval-augmented routing recommendation (read-only). Combines the keyword router with an
    entity-grounded KG signal and a corpus-content search so the route reflects what the corpus
    actually knows; returns supporting facts (each with a verified flag), how many are UNVERIFIED,
    and task_outcomes win-rates. Never writes."""
    kw_domains = route_domains(query, primary_hint=hint, max_files=3, max_chars=8000)
    corpus_domains, corpus_facts = _corpus_domain_search(conn, query, limit=max_facts)
    entity_domains, matched_entities = _entity_domain_votes(conn, query)

    # Prefer the keyword router when it hits (cheap, precise); then the entity-grounded
    # KG signal (corpus-derived term→domain mapping); then the corpus-content LIKE signal
    # (covers remaining blind spots); else the explicit hint.
    primary = (kw_domains[0]["domain"] if kw_domains
               else entity_domains[0]["domain"] if entity_domains
               else corpus_domains[0] if corpus_domains
               else hint)

    # Supporting facts: entity-linked facts FIRST (grounded via fact_entities —
    # a fact linked to the query's entities is evidence even when its text
    # shares no query substring), topped up with corpus-matched facts, then the
    # primary domain's top facts as a last resort. The 2026-07-03 audit showed
    # pure LIKE ranking buried the single most relevant fact for
    # "gemma4-31b OOM" below generic high-confirmation facts.
    facts = []
    if matched_entities:
        ph = ",".join("?" * len(matched_entities))
        facts = _routing_facts(
            conn, f"f.id IN (SELECT fact_id FROM fact_entities WHERE entity_id IN ({ph}))",
            matched_entities, max_facts)
    seen_ids = {f["id"] for f in facts}
    facts += [f for f in corpus_facts if f["id"] not in seen_ids][:max(0, max_facts - len(facts))]
    if not facts and primary:
        facts = _routing_facts(conn, "f.domain = ?", (primary,), max_facts)

    winrates = []
    has_to = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='task_outcomes'").fetchone()[0]
    if has_to:
        rows = conn.execute(
            "SELECT COALESCE(scope,''), COUNT(*), COALESCE(SUM(success),0) "
            "FROM task_outcomes GROUP BY scope ORDER BY 3 DESC").fetchall()
        winrates = [{"scope": s, "total": t, "success": su, "rate": (su / t if t else 0.0)}
                    for s, t, su in rows]

    return {
        "query": query,
        "domains": kw_domains,
        "corpus_domains": corpus_domains,
        "entity_domains": entity_domains,
        "matched_entities": matched_entities,
        "primary_domain": primary,
        "supporting_facts": facts,
        "unverified_supporting": sum(1 for f in facts if not f["verified"]),
        "outcome_winrates": winrates,
    }


def cmd_route_suggest(args):
    """Retrieval-augmented routing recommendation grounded in corpus facts (read-only).

    Unlike 'route' (keyword domains only), this returns the supporting facts + how many are
    UNVERIFIED + outcome win-rates. Usage: gaius route-suggest <task...> [--hint D] [--json]
    """
    p = argparse.ArgumentParser(prog="gaius route-suggest")
    p.add_argument("query", nargs="+", help="task / query text to route")
    p.add_argument("--hint", default=None, help="primary domain hint")
    p.add_argument("--max-facts", type=int, default=5)
    p.add_argument("--json", action="store_true")
    ns = p.parse_args(args)
    query = " ".join(ns.query)

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)  # read-only: routing never mutates
    res = route_suggest(conn, query, hint=ns.hint, max_facts=ns.max_facts)

    if ns.json:
        print(json.dumps(res, indent=2))
        return
    print(f"\nROUTE: {query[:100]}{'...' if len(query) > 100 else ''}")
    print(f"  primary domain: {res['primary_domain']}")
    if res["domains"]:
        print("  candidates: " + ", ".join(f"{d['domain']}({d['score']:.2f})" for d in res["domains"]))
    if res["entity_domains"]:
        ents = ", ".join(res["matched_entities"][:6])
        votes = ", ".join(f"{d['domain']}({d['fact_count']})" for d in res["entity_domains"])
        print(f"  entity signal: [{ents}] → {votes}")
    if res["supporting_facts"]:
        print(f"  supporting facts ({res['unverified_supporting']}/{len(res['supporting_facts'])} UNVERIFIED):")
        for f in res["supporting_facts"]:
            mark = "✓" if f["verified"] else "⚠"
            print(f"    {mark} [{f['id']}] {f['text']}")
    if res["outcome_winrates"]:
        print("  scope win-rates (from task_outcomes):")
        for w in res["outcome_winrates"][:5]:
            print(f"    {w['scope'] or '(none)'}: {w['success']}/{w['total']} ({w['rate']*100:.0f}%)")
    print()
