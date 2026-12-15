"""gaius.maturity — fact-maturity / training-readiness scoring + CLI.

Read-only analytics over facts.db: the maturity score, the readiness commands
(``maturity`` / ``readiness`` / ``snapshot`` / ``governor`` / ``route``), and the
scoring weight tables (PROVENANCE_WEIGHT, OUTCOME_MODIFIER, SOURCE_RELIABILITY,
CROSS_MODEL_MULTIPLIER, NO_DECAY_PROVENANCES, MATURITY_BOOTSTRAP_MIN). The decay/rescore
commands moved home in the Phase-A split (2026-08-13): cmd_decay, cmd_rescore
and volatility_recency now live here with the tables they consume.

Facade convention (see ARCHITECTURE.md): shared helpers imported from gaius._core
at top; _core re-imports this module's public symbols before the COMMANDS dict.
"""
import argparse
import glob
import os
import json
import math
import sys
from datetime import datetime, timezone

try:
    import yaml
except ImportError:  # pragma: no cover
    yaml = None

# imports from gaius._core (shared hub) — circular-by-design, see ARCHITECTURE.md
from gaius.evidence import (
    NO_DECAY_PROVENANCES, REVIEW_STATE_WEIGHT, evidence_age_days, parse_time, review_weight, support_counts,
)
from gaius._core import (
    init_db, load_domain_specs, DOMAIN_KEYWORDS, READINESS_THRESHOLDS,
    DEFAULT_READINESS, route_domains, SPECS_DIR, HAS_YAML,
)


PROVENANCE_WEIGHT = {
    "automated":           0.7,
    "auto-mined":          0.6,   # machine-mined from session JSONLs, unreviewed (78% of corpus)
    "structured_reasoning": 0.8,
    "compaction":          0.9,
    "distillation":        0.85,  # relay agent output — structured, validated intent
    "finding":             1.0,
    "procedure":           0.9,
    "mcp-session":         0.8,   # agent deliberately recorded mid-session
    "human_reviewed":      1.0,
}

OUTCOME_MODIFIER = {
    "confirmed":      1.0,   # unverified legacy outcome label
    "open_question":  0.7,
    "refuted":        0.3,
    None:             1.0,
}

MATURITY_BOOTSTRAP_MIN = 20   # need at least this many facts to compute score

# Multiple sessions and model families provide a diversity signal. Their
# sources may be correlated, so never treat that signal as verification.
# Three-tier hierarchy:
#   single-session baseline  <  cold-start same-model convergence  <  cross-model (this)
# Configurable: adjust here without touching scoring logic.
CROSS_MODEL_MULTIPLIER = 1.5

# Source reliability — discounts autonomous (machine-generated) facts to prevent
# hallucination reinforcement loops (G1). Domain files are curated ground truth.
SOURCE_RELIABILITY = {
    "autonomous": 0.7,   # machine-generated (briefing CronJob, Tier 2 triage)
    "human":      1.0,   # interactive sessions (default, backward compat)
    "domain":     1.2,   # curated domain/*.md files
}

# Keep analytics and both score writers on the same evidence columns. Raw
# confirmation_count survives for compatibility with historical exports only.
_EVIDENCE_COLUMNS = (
    "domain, confirmation_count, provenance, outcome, first_seen, last_seen, "
    "model_families, source, sessions, fact_type, human_reviewed_at, confidence_source, "
    "last_verified_at, last_verification_result, conflict_with, review_state, is_inference"
)
_ACTIVE = ("tombstoned_at IS NULL AND COALESCE(outcome, '') != 'rejected' "
           "AND COALESCE(review_state, '') != 'rejected'")


def _maturity_rows(conn):
    return conn.execute(
        f"SELECT {_EVIDENCE_COLUMNS} FROM facts WHERE {_ACTIVE} "
        "AND COALESCE(training_excluded, 0) = 0 ORDER BY domain"
    ).fetchall()


def _maturity_score(facts: list[dict], decay_rate: float = 0.005) -> float:
    """Average bounded per-fact support. No one row can mature a domain."""
    now = datetime.now(timezone.utc)
    total = len(facts)
    if total < MATURITY_BOOTSTRAP_MIN:
        return 0.0

    weighted_sum = 0.0
    for row in facts:
        sessions, diverse = support_counts(row)
        prov_key = row["provenance"] or "automated"
        prov = PROVENANCE_WEIGHT.get(prov_key, 0.5)
        out = OUTCOME_MODIFIER.get(row["outcome"], 1.0)
        age = evidence_age_days(row, now)
        decay = volatility_recency(prov_key, row["fact_type"], age, decay_rate,
                                   inferred=row["is_inference"])
        cross_mult = CROSS_MODEL_MULTIPLIER if diverse else 1.0
        source_mult = SOURCE_RELIABILITY.get(row["source"] or "human", 1.0)
        # Bound support before freshness, so many sightings cannot cancel decay.
        support = sessions * prov * cross_mult * source_mult
        weighted_sum += min(1.0, support) * out * decay * review_weight(row)
    return weighted_sum / total


def cmd_maturity(args):
    """Print per-domain maturity scores derived from facts.db."""
    import argparse as _ap
    parser = _ap.ArgumentParser(prog="gaius maturity")
    parser.add_argument("--domain", type=str, default=None,
                        help="Show detail for a single domain")
    parsed = parser.parse_args(args)

    conn = init_db()
    domain_specs = load_domain_specs()

    # Fetch all facts grouped by domain (exclude training_excluded facts)
    rows = _maturity_rows(conn)
    by_domain: dict[str, list] = {}
    for row in rows:
        by_domain.setdefault(row["domain"], []).append(row)

    # Load full YAML specs (for maturity_decay_rate) separately from keyword index
    full_specs: dict[str, dict] = {}
    if HAS_YAML and SPECS_DIR.exists():
        for spec_file in SPECS_DIR.glob("*.yaml"):
            try:
                with open(spec_file) as f:
                    spec = yaml.safe_load(f)
                if isinstance(spec, dict):
                    full_specs[spec.get("domain", spec_file.stem)] = spec
            except Exception:
                pass

    if parsed.domain:
        domains = [parsed.domain] if parsed.domain in by_domain else []
    else:
        domains = sorted(by_domain.keys())

    if not domains:
        print("No facts found." if not by_domain else f"Domain '{parsed.domain}' not found.")
        return

    header = f"{'Domain':<22} {'Facts':>6}  {'Score':>6}  {'Maturity':>10}"
    print(header)
    print("─" * len(header))

    for domain in domains:
        facts = by_domain[domain]
        spec  = full_specs.get(domain, {})
        rate  = spec.get("maturity_decay_rate", 0.005)
        score = _maturity_score(facts, decay_rate=rate)
        n     = len(facts)
        bar_len = int(score * 20)
        bar   = "█" * bar_len + "░" * (20 - bar_len)
        status = "▲ LIVE" if score >= 0.45 else ("~ warm" if score >= 0.25 else "· cold")
        if n < MATURITY_BOOTSTRAP_MIN:
            status = f"  ({n} facts, need {MATURITY_BOOTSTRAP_MIN})"
            bar    = "░" * 20
            score  = 0.0
        print(f"{domain:<22} {n:>6}  {score:>6.3f}  {bar}  {status}")

    print()
    print(f"Total facts: {sum(len(v) for v in by_domain.values())}")
    if not parsed.domain:
        alive = sum(1 for d in domains
                    if len(by_domain[d]) >= MATURITY_BOOTSTRAP_MIN
                    and _maturity_score(by_domain[d],
                                        full_specs.get(d, {}).get("maturity_decay_rate", 0.005)) >= 0.45)
        print(f"Live domains (score ≥ 0.45): {alive}/{len(domains)}")


def cmd_readiness(args):
    """Show domain training readiness against thresholds."""
    conn = init_db()
    
    # Query domain scores
    rows = _maturity_rows(conn)
    by_domain = {}
    for row in rows:
        by_domain.setdefault(row["domain"], []).append(row)

    # Load specs for decay rates
    full_specs = {}
    if HAS_YAML and SPECS_DIR.exists():
        for spec_file in SPECS_DIR.glob("*.yaml"):
            try:
                with open(spec_file) as f:
                    spec = yaml.safe_load(f)
                if isinstance(spec, dict):
                    full_specs[spec.get("domain", spec_file.stem)] = spec
            except Exception:
                pass

    header = f"{'Domain':<22} {'Facts':>6} {'Score':>6} {'Status':<10} {'Threshold'}"
    print(header)
    print("─" * len(header))

    domains = sorted(DOMAIN_KEYWORDS.keys())
    for domain in domains:
        facts = by_domain.get(domain, [])
        n = len(facts)
        
        spec = full_specs.get(domain, {})
        rate = spec.get("maturity_decay_rate", 0.005)
        score = _maturity_score(facts, decay_rate=rate) if n >= MATURITY_BOOTSTRAP_MIN else 0.0
        
        thresh = READINESS_THRESHOLDS.get(domain, DEFAULT_READINESS)
        t_score = thresh["score"]
        t_facts = thresh["min_facts"]
        
        status = "NOT READY"
        if score >= t_score and n >= t_facts:
            status = "▲ READY"
        elif score >= t_score * 0.8 and n >= t_facts * 0.8:
            status = "~ MARGINAL"
            
        print(f"{domain:<22} {n:>6} {score:>6.3f} {status:<10} (score ≥ {t_score}, facts ≥ {t_facts})")

def cmd_snapshot(args):
    """Output a maturity + readiness snapshot as JSON for observatory telemetry.

    Writes to stdout (or --output FILE). Designed to be run from a CronJob:
      python gaius snapshot --json | curl -X POST .../observatory/maturity/ingest
    """
    import argparse as _ap
    parser = _ap.ArgumentParser(prog="gaius snapshot")
    parser.add_argument("--output", "-o", type=str, default=None,
                        help="Output file path (default: stdout)")
    parsed = parser.parse_args(args)

    conn = init_db()
    rows = _maturity_rows(conn)
    by_domain = {}
    for row in rows:
        by_domain.setdefault(row["domain"], []).append(row)

    full_specs = {}
    if HAS_YAML and SPECS_DIR.exists():
        for spec_file in SPECS_DIR.glob("*.yaml"):
            try:
                with open(spec_file) as f:
                    spec = yaml.safe_load(f)
                if isinstance(spec, dict):
                    full_specs[spec.get("domain", spec_file.stem)] = spec
            except Exception:
                pass

    all_domains = sorted(set(list(by_domain.keys()) + list(DOMAIN_KEYWORDS.keys())))
    total_facts = sum(len(v) for v in by_domain.values())
    live_count = 0
    domains_out = []

    for domain in all_domains:
        facts = by_domain.get(domain, [])
        n = len(facts)
        spec = full_specs.get(domain, {})
        rate = spec.get("maturity_decay_rate", 0.005)
        score = _maturity_score(facts, decay_rate=rate) if n >= MATURITY_BOOTSTRAP_MIN else 0.0

        thresh = READINESS_THRESHOLDS.get(domain, DEFAULT_READINESS)
        t_score = thresh["score"]
        t_facts = thresh["min_facts"]
        ready = score >= t_score and n >= t_facts

        if score >= 0.45 and n >= MATURITY_BOOTSTRAP_MIN:
            status = "live"
            live_count += 1
        elif score >= 0.25 and n >= MATURITY_BOOTSTRAP_MIN:
            status = "warm"
        elif n >= MATURITY_BOOTSTRAP_MIN:
            status = "cold"
        else:
            status = "bootstrap"

        # Compute per-domain raw stats for client-side recomputation
        provenance_counts = {}
        total_conf = 0
        total_age = 0.0
        cross_model_count = 0
        now_snap = datetime.now(timezone.utc)
        for row in facts:
            prov_key = row["provenance"] if row["provenance"] else "automated"
            provenance_counts[prov_key] = provenance_counts.get(prov_key, 0) + 1
            support, diverse = support_counts(row)
            total_conf += support
            cross_model_count += int(diverse)
            try:
                fs = datetime.fromisoformat(row["first_seen"])
                if fs.tzinfo is None:
                    fs = fs.replace(tzinfo=timezone.utc)
                total_age += (now_snap - fs).total_seconds() / 86400
            except (TypeError, ValueError):
                pass

        domains_out.append({
            "domain": domain,
            "facts": n,
            "score": round(score, 4),
            "status": status,
            "ready": ready,
            "threshold_score": t_score,
            "threshold_facts": t_facts,
            "provenance_counts": provenance_counts,
            "mean_age_days": round(total_age / n, 2) if n > 0 else 0,
            "avg_confirmation": round(total_conf / n, 3) if n > 0 else 0,
            "cross_model_frac": round(cross_model_count / n, 4) if n > 0 else 0,
        })

    snapshot = {
        "snapshot_date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
        "snapshot_ts": datetime.now(timezone.utc).isoformat(),
        "gaius_version": "2",
        "total_facts": total_facts,
        "live_domains": live_count,
        "domains": domains_out,
    }

    output = json.dumps(snapshot, indent=2)
    if parsed.output:
        with open(parsed.output, "w") as f:
            f.write(output)
        print(f"Snapshot written to {parsed.output} ({total_facts} facts, {live_count} live domains)",
              file=sys.stderr)
    else:
        print(output)


def cmd_governor(args):
    """Show which principals have recorded which facts.

    Four states per fact:
      both-confirm   — both principals have recorded a sighting
      primary-only   — only principal-a confirmed (gap: principal-b hasn't seen this)
      secondary-only — only principal-b confirmed (gap: principal-a hasn't seen this)
      both-disagree  — reserved; requires content comparison (TBD)
    """
    import argparse as _ap
    parser = _ap.ArgumentParser(prog="gaius governor")
    parser.add_argument("--domain", type=str, default=None,
                        help="Filter to a single domain")
    parser.add_argument("--state", type=str, default=None,
                        choices=["both-confirm", "primary-only", "secondary-only"],
                        help="Filter to a specific state")
    parser.add_argument("--principal-a", type=str, default="operator",
                        help="Primary principal name (default: operator)")
    parser.add_argument("--principal-b", type=str, default="gemini",
                        help="Secondary principal name (default: gemini)")
    parser.add_argument("--limit", type=int, default=20,
                        help="Max facts to show per state (default: 20)")
    parsed = parser.parse_args(args)

    pa = parsed.principal_a
    pb = parsed.principal_b

    conn = init_db()

    domain_clause = "AND domain = ?" if parsed.domain else ""
    domain_params = (parsed.domain,) if parsed.domain else ()

    def fetch_state(label, where_clause, params):
        sql = f"""
            SELECT domain, fact_key, fact_text, principals, confirmation_count, score
            FROM facts
            WHERE {_ACTIVE}
            {domain_clause}
            AND {where_clause}
            ORDER BY domain, score DESC
            LIMIT ?
        """
        return conn.execute(sql, domain_params + params + (parsed.limit,)).fetchall()

    # Principal names are data. Match a literal JSON string, including
    # embedded quotes and SQL wildcard characters, with bound parameters.
    pair = (json.dumps(pa), json.dumps(pb))
    states = {
        "both-confirm": ("instr(principals, ?) > 0 AND instr(principals, ?) > 0", pair),
        "primary-only": ("instr(principals, ?) > 0 AND instr(principals, ?) = 0", pair),
        "secondary-only": ("instr(principals, ?) = 0 AND instr(principals, ?) > 0", pair),
    }

    if parsed.state:
        states_to_show = {parsed.state: states[parsed.state]}
    else:
        states_to_show = states

    for state_label, (where, params) in states_to_show.items():
        rows = fetch_state(state_label, where, params)
        count_sql = f"""
            SELECT COUNT(*) FROM facts
            WHERE {_ACTIVE}
            {domain_clause}
            AND {where}
        """
        total = conn.execute(count_sql, domain_params + params).fetchone()[0]

        print(f"\n── {state_label} ({total} facts) {'─' * max(0, 50 - len(state_label) - len(str(total)) - 12)}")
        if not rows:
            print("  (none)")
            continue
        for row in rows:
            principals_list = json.loads(row["principals"] or "[]")
            p_str = ",".join(principals_list) if principals_list else "?"
            print(f"  [{row['domain']}] {row['fact_key'][:60]}  ({p_str})  score={row['score']:.2f}")
            if parsed.state:
                # Show fact text when filtered to one state
                print(f"    {row['fact_text'][:120]}")

    print()
    print("Principal overlap indicates recorded sightings. Verify claims independently.")


def cmd_route(args):
    """Route a query to relevant domain files for RAG injection."""
    import argparse
    parser = argparse.ArgumentParser(prog="gaius route",
                                     description="Route a query to domain context files")
    parser.add_argument("query", nargs="+", help="Query text to route")
    parser.add_argument("--hint", type=str, default=None,
                        help="Primary domain hint (e.g. from question metadata)")
    parser.add_argument("--max-files", type=int, default=3)
    parser.add_argument("--max-chars", type=int, default=10000)
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    parsed = parser.parse_args(args)

    query = " ".join(parsed.query)
    results = route_domains(query, primary_hint=parsed.hint,
                            max_files=parsed.max_files, max_chars=parsed.max_chars)

    if parsed.json:
        print(json.dumps(results, indent=2))
        return

    if not results:
        print("No domain matches found.")
        return

    print(f"Query: {query[:100]}{'...' if len(query) > 100 else ''}")
    if parsed.hint:
        print(f"Hint:  {parsed.hint}")
    print()
    for i, r in enumerate(results):
        tag = " (primary)" if i == 0 else ""
        print(f"  {r['domain']:<16} score={r['score']:.3f}  budget={r['budget']}c{tag}")


# ── Decay / rescore (moved from _core in the Phase-A split, 2026-08-13) ─────
from gaius.kg import kg_index_fact, refresh_entity_domains  # noqa: E402  (kg precedes maturity in the facade order)
from gaius.extract import _seeded_score  # noqa: E402


def volatility_recency(prov_key: str, fact_type: str, age_days: float | None,
                       rate: float, *, inferred=False) -> float:
    """Stored-score recency follows the ranker's volatility precedence.

    These commands use the operator-configurable rate rather than the fixed
    half-lives in search. Unknown ages have half weight on decaying paths.
    """
    if inferred in (True, 1, "1") or fact_type == "live":
        rate *= 3.0
    elif prov_key in NO_DECAY_PROVENANCES or fact_type in ("structural", "procedure", "finding"):
        return 1.0
    return math.exp(-rate * age_days) if age_days is not None else 0.5


def cmd_decay(args):
    """Apply time-based score decay to all facts.

    Facts decay from first observation or credible review. Dates of repeated
    mentions only affect the opt-in retirement TTL. Old single-confirmation facts
    decay toward a floor (never fully zero — historical value persists).

    Designed to run nightly via gaius-nightly-sync.

    Score formula:
        base = max(provenance_weight × source_reliability × cross_model, content_seed) × outcome_modifier
        recency = exp(-decay_rate × days_since_evidence)
        confirmation_boost = min(log2(distinct_sessions + 1), 3.0) / 3.0
        score = clamp(base × (0.3 + 0.7 × recency) × (0.5 + 0.5 × confirmation_boost), FLOOR, 1.0)

    Floor = 0.1 (facts never fully disappear from inject results).
    No-decay provenances (findings, procedures) get recency = 1.0.
    """
    import argparse as _ap
    import math

    parser = _ap.ArgumentParser(prog="gaius decay")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show what would change without updating")
    parser.add_argument("--rate", type=float, default=0.02,
                        help="Decay rate per day (default: 0.02 ≈ half-life ~35 days)")
    parser.add_argument("--floor", type=float, default=0.1,
                        help="Minimum score floor (default: 0.1)")
    parser.add_argument("--live-ttl-days", type=float, default=0.0,
                        help="Soft-tombstone live facts last seen and last checked over N "
                             "days ago (0 = disabled; env: GAIUS_LIVE_TTL_DAYS). "
                             "⚠ NO liveness re-check — retires on age alone, so use a "
                             "conservative (large) value.")
    parsed = parser.parse_args(args)

    conn = init_db()
    now = datetime.now(timezone.utc)
    rate = parsed.rate
    floor = parsed.floor
    # Item 4 (flag-gated, DEFAULT-OFF): resolve the 'live' TTL. Explicit flag (>0) wins,
    # else env GAIUS_LIVE_TTL_DAYS, else disabled. Disabled = the tombstone branch below
    # never fires.
    live_ttl_days = parsed.live_ttl_days
    if live_ttl_days <= 0:
        try:
            live_ttl_days = float(os.environ.get("GAIUS_LIVE_TTL_DAYS", "0") or "0")
        except ValueError:
            live_ttl_days = 0.0
    live_ttl_enabled = live_ttl_days > 0
    tombstones: list = []

    facts = conn.execute(
        f"SELECT id, fact_key, fact_text, score, {_EVIDENCE_COLUMNS} FROM facts WHERE {_ACTIVE}"
    ).fetchall()

    updates = []
    buckets = {"raised": 0, "decayed": 0, "unchanged": 0}

    for fact in facts:
        # Base weights (same as _maturity_score)
        prov_key = fact["provenance"] if fact["provenance"] else "automated"
        prov = PROVENANCE_WEIGHT.get(prov_key, 0.5)
        out = OUTCOME_MODIFIER.get(fact["outcome"], 1.0)
        source_mult = SOURCE_RELIABILITY.get(fact["source"] or "human", 1.0)

        conf, diverse = support_counts(fact)
        cross_mult = CROSS_MODEL_MULTIPLIER if diverse else 1.0

        # Content-seeded floor: an incident/postmortem fact must not score like
        # boilerplate just because both are auto-mined. Deterministic (regex on
        # fact_text), so nightly re-runs stay idempotent — no compounding.
        seed = _seeded_score(fact["fact_text"] or "")
        base = max(prov * source_mult * cross_mult, seed) * out

        evidence_age = evidence_age_days(fact, now)
        recency = volatility_recency(prov_key, fact["fact_type"], evidence_age, rate,
                                     inferred=fact["is_inference"])

        # Retirement is opt-in. A recent sighting or successful check
        # protects a live claim. Unknown dates cannot establish expiry.
        if live_ttl_enabled and fact["fact_type"] == "live":
            seen = parse_time(fact["last_seen"])
            if (seen and (now - seen).total_seconds() / 86400 > live_ttl_days
                    and evidence_age is not None and evidence_age > live_ttl_days):
                tombstones.append((fact["id"], fact["last_seen"], fact["last_verified_at"]))
                continue

        # Confirmation boost (log scale, capped at 3.0)
        conf_boost = min(math.log2(conf + 1), 3.0) / 3.0

        # Final score
        new_score = round(max(floor, min(1.0,
            base * (0.3 + 0.7 * recency) * (0.5 + 0.5 * conf_boost)
        )), 4)

        old_score = round(fact["score"] or 0.5, 4)
        if new_score != old_score:
            updates.append((new_score, fact["id"]))
            if new_score > old_score:
                buckets["raised"] += 1
            else:
                buckets["decayed"] += 1
        else:
            buckets["unchanged"] += 1

    if parsed.dry_run:
        print(f"Dry run: {len(facts)} facts analyzed")
        print(f"  Would raise:  {buckets['raised']}")
        print(f"  Would decay:  {buckets['decayed']}")
        print(f"  Unchanged:    {buckets['unchanged']}")
        if live_ttl_enabled:
            print(f"  Would tombstone (live, last_seen age > {live_ttl_days:g}d): {len(tombstones)}")
        if updates:
            # Show sample changes
            sample = updates[:10]
            for new_score, fid in sample:
                f = next(r for r in facts if r["id"] == fid)
                print(f"  [{f['domain']}] {f['score']:.4f} → {new_score:.4f}  "
                      f"{(f['fact_key'] or '')[:40]}")
        return

    # Soft-tombstone stale 'live' facts (item 4). Empty unless the TTL flag is set.
    if tombstones:
        now_iso = now.isoformat()
        tomb_reason = (f"live-ttl: last_seen age > {live_ttl_days:g}d "
                       f"(gaius decay; no liveness re-check)")
        # A review/import may have refreshed the fact while computing scores.
        retired = conn.executemany(
            "UPDATE facts SET tombstoned_at = ?, tombstone_reason = ? WHERE id = ? "
            "AND tombstoned_at IS NULL AND fact_type='live' AND last_seen IS ? "
            "AND last_verified_at IS ?",
            [(now_iso, tomb_reason, *row) for row in tombstones])

    if updates:
        conn.executemany("UPDATE facts SET score = ? WHERE id = ?", updates)

    if not updates and not tombstones:
        print(f"All {len(facts)} facts unchanged.")
        return

    conn.commit()
    msg = (f"Decayed {len(facts)} facts: "
           f"↑{buckets['raised']} raised, ↓{buckets['decayed']} decayed, "
           f"={buckets['unchanged']} unchanged")
    if tombstones:
        msg += f", ⚰{retired.rowcount} live-TTL tombstoned"
    print(msg)


def cmd_rescore(args):
    """Recompute all fact scores using fact_type-based provenance mapping.

    The original auto-mined provenance gives everything the same weight (0.5).
    fact_types were reclassified in 2026-05-02 but scores were never recomputed.
    This command fixes that by mapping fact_type → provenance, then applying
    the decay formula with updated base scores.

    Mapping:
        finding    → provenance 'finding'              (weight 1.0)
        procedure  → provenance 'procedure'            (weight 0.9)
        security   → provenance 'structured_reasoning' (weight 0.8)
        operational→ provenance 'automated'            (weight 0.7)
        structural → provenance 'automated'            (weight 0.7)
        observation→ default                           (weight 0.5)
    """
    import math

    parser = argparse.ArgumentParser(prog="gaius rescore")
    parser.add_argument("--dry-run", action="store_true",
                        help="Show distribution change without updating")
    parser.add_argument("--rate", type=float, default=0.02,
                        help="Decay rate per day (default: 0.02)")
    parser.add_argument("--floor", type=float, default=0.1,
                        help="Minimum score floor (default: 0.1)")
    parser.add_argument("--update-provenance", action="store_true",
                        help="Also update provenance column based on fact_type")
    parser.add_argument("--rebuild-kg", action="store_true",
                        help="Rebuild knowledge graph from all facts (entity + relation extraction)")
    parsed = parser.parse_args(args)

    # fact_type → provenance mapping
    FACT_TYPE_PROVENANCE = {
        "finding":     "finding",
        "procedure":   "procedure",
        "security":    "structured_reasoning",
        "operational": "automated",
        "structural":  "automated",
        "observation": "automated",
        "live":        "automated",   # volatile state — base weight as operational; decay differentiates
    }

    conn = init_db()
    now = datetime.now(timezone.utc)
    rate = parsed.rate
    floor = parsed.floor

    facts = conn.execute(
        f"SELECT id, fact_key, fact_text, score, {_EVIDENCE_COLUMNS} FROM facts WHERE {_ACTIVE}"
    ).fetchall()

    updates = []
    prov_updates = []
    old_dist = {}
    new_dist = {}

    for fact in facts:
        old_score = round(fact["score"] or 0.5, 4)
        old_bucket = round(old_score, 1)
        old_dist[old_bucket] = old_dist.get(old_bucket, 0) + 1

        # Map fact_type to effective provenance
        ft = fact["fact_type"] or "operational"
        effective_prov = FACT_TYPE_PROVENANCE.get(ft, "automated")
        prov_weight = PROVENANCE_WEIGHT.get(effective_prov, 0.5)

        # Outcome modifier
        out = OUTCOME_MODIFIER.get(fact["outcome"], 1.0)

        # Source reliability
        source_mult = SOURCE_RELIABILITY.get(fact["source"] or "human", 1.0)

        conf, diverse = support_counts(fact)
        cross_mult = CROSS_MODEL_MULTIPLIER if diverse else 1.0

        # Same content-seeded floor as cmd_decay — rescore and decay must agree,
        # or a manual rescore clobbers seeded scores until the next nightly.
        seed = _seeded_score(fact["fact_text"] or "")
        base = max(prov_weight * source_mult * cross_mult, seed) * out

        evidence_age = evidence_age_days(fact, now)
        recency = volatility_recency(effective_prov, fact["fact_type"], evidence_age, rate,
                                     inferred=fact["is_inference"])

        # Confirmation boost
        conf_boost = min(math.log2(conf + 1), 3.0) / 3.0

        new_score = round(max(floor, min(1.0,
            base * (0.3 + 0.7 * recency) * (0.5 + 0.5 * conf_boost)
        )), 4)

        new_bucket = round(new_score, 1)
        new_dist[new_bucket] = new_dist.get(new_bucket, 0) + 1

        if new_score != old_score:
            updates.append((new_score, fact["id"]))

        # Track provenance updates
        if parsed.update_provenance and fact["provenance"] == "auto-mined":
            prov_updates.append((effective_prov, fact["id"]))

    # Report
    print(f"Rescore analysis: {len(facts)} active facts")
    print(f"  Would update: {len(updates)} scores")
    if prov_updates:
        print(f"  Would update: {len(prov_updates)} provenances")

    print(f"\n  Score distribution (before → after):")
    all_buckets = sorted(set(list(old_dist.keys()) + list(new_dist.keys())))
    for b in all_buckets:
        old_c = old_dist.get(b, 0)
        new_c = new_dist.get(b, 0)
        delta = new_c - old_c
        bar = "█" * (new_c // 20) if new_c > 0 else ""
        print(f"    {b:.1f}: {old_c:>5} → {new_c:>5} ({delta:+d}) {bar}")

    if parsed.dry_run:
        print("\n  --dry-run: no changes written")
        return

    # Apply updates
    conn.executemany("UPDATE facts SET score = ? WHERE id = ?", updates)
    if prov_updates:
        conn.executemany("UPDATE facts SET provenance = ? WHERE id = ?", prov_updates)
    conn.commit()

    print(f"\n  ✓ Updated {len(updates)} scores" +
          (f", {len(prov_updates)} provenances" if prov_updates else ""))

    # Optional KG rebuild
    if parsed.rebuild_kg:
        print("\n  Rebuilding knowledge graph...")
        # Clear existing KG (incl. fact links + the incremental-index watermark)
        conn.execute("DELETE FROM entities")
        conn.execute("DELETE FROM triples")
        conn.execute("DELETE FROM fact_entities")
        conn.execute("UPDATE facts SET kg_indexed_at = NULL")
        conn.commit()

        kg_count = 0
        for fact in facts:
            text = fact["fact_text"] or ""
            if len(text) < 20:
                continue
            # SAVEPOINT: a partial kg_index_fact failure must roll back all its
            # writes, or the fact stays un-stamped with triples half-written and
            # the next incremental index double-counts co-occurrence weights.
            try:
                conn.execute("SAVEPOINT kg_rebuild")
                kg_index_fact(conn, fact["id"], text, fact["domain"] or "general",
                              timestamp=fact["first_seen"])
                conn.execute("RELEASE SAVEPOINT kg_rebuild")
                kg_count += 1
            except Exception:
                try:
                    conn.execute("ROLLBACK TO SAVEPOINT kg_rebuild")
                    conn.execute("RELEASE SAVEPOINT kg_rebuild")
                except Exception:
                    pass

        refresh_entity_domains(conn)
        conn.commit()
        ent_count = conn.execute("SELECT count(*) FROM entities").fetchone()[0]
        tri_count = conn.execute("SELECT count(*) FROM triples").fetchone()[0]
        print(f"  ✓ KG rebuilt: {ent_count} entities, {tri_count} triples (from {kg_count} facts)")
