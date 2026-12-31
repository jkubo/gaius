"""Read-only, local domain suggestions from reviewed signals and linked emissions.

Every output label comes from the vocabulary below. Session and record identities
are used only to measure repetition. No extracted text or local names leave here.
"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from hashlib import blake2s
import json
from pathlib import Path
import re
import sqlite3
import time

from gaius.evidence import parse_time, review_weight, session_identity, verification_status
from gaius.extract import has_credential
from gaius.search import active_filter


# One parent and several literal terms per theme. Ambiguous matches abstain.
_THEMES = {
    "dns": ("networking", "dns coredns resolver nameserver cname subdomain nxdomain ttl"),
    "routing": ("networking", "route routes routing tunnel vpn subnet cidr mtu gateway"),
    "ingress": ("networking", "ingress proxy traefik upstream hostname middleware passthrough"),
    "identity": ("security", "oauth oauth2 oidc authentication login sso jwt cookie identity"),
    "permissions": ("security", "authorization permission permissions role roles rbac privilege access"),
    "certificates": ("security", "tls ssl certificate certificates issuer acme renewal pem"),
    "credentials": ("security", "vault credentials credential password redaction rotation secrets"),
    "backups": ("storage", "backup backups restore recovery snapshots snapshot retention"),
    "replication": ("storage", "replica replicas replication quorum failover fencing drbd linstor"),
    "volumes": ("storage", "volume volumes persistent pvc csi mount filesystem disk"),
    "object-storage": ("storage", "object objects bucket buckets s3 filer archive multipart"),
    "metrics": ("observability", "metrics metric prometheus grafana scrape exporter dashboard"),
    "logging": ("observability", "logs logging log collector aggregation loki journal"),
    "alerting": ("observability", "alert alerts alerting alertmanager notification severity escalation"),
    "releases": ("gitops", "release releases rollout deploy deployment rollback canary helm"),
    "configuration": ("gitops", "ansible playbook inventory configuration manifests reconcile gitops"),
    "testing": ("quality", "test tests pytest coverage fixture fixtures assertion regression"),
    "builds": ("quality", "build builds compile compiler pipeline ci workflow dependencies package"),
    "code-review": ("quality", "review reviewer diff commit merge branch patch pull"),
    "scheduling": ("services", "schedule scheduler scheduled job jobs cron cronjob batch"),
    "orchestration": ("services", "kubernetes k3s pod pods cluster namespace daemonset container"),
    "databases": ("services", "database schema migration sqlite postgres query transaction indexes"),
    "search-ranking": ("retrieval", "retrieval search ranking rank bm25 embedding embeddings cosine"),
    "context-delivery": ("retrieval", "context prompt injection tokens budget clipping hook"),
    "accessibility": ("frontend", "contrast keyboard accessibility focus screen reader aria"),
}
_GENERIC = {"general", "operational", "ops", "misc", "other", "uncategorized",
            "infrastructure", "engineering", "development", "platform", "automation"}
_LABELS = _GENERIC | set(_THEMES) | {v[0] for v in _THEMES.values()}
_WORD = re.compile(r"(?<![\w.@/-])[a-z][a-z0-9]{1,31}(?![\w@/-]|\.[a-z0-9])")
_THRESHOLDS = {
    "domain_facts": 40, "theme_facts": 10, "theme_sessions": 5,
    "max_origin_share": .4, "terms_per_fact": 2, "term_variety": 3,
    "branches_per_source": 3, "min_remainder": 10,
    "linked_prompts": 20, "recipient_sessions": 5, "unique_session_facts": 50,
    "min_coverage": .8, "share_gap": .10, "share_ratio": 2, "overrepresented_sessions": 3,
}


def _vocabulary():
    from gaius._core import _gaius_cfg
    cfg = _gaius_cfg.get("domain_advice", {})
    cfg = cfg if isinstance(cfg, dict) else {}
    aliases = cfg.get("aliases", {})
    keywords = cfg.get("theme_keywords", {})
    aliases = aliases if isinstance(aliases, dict) else {}
    keywords = keywords if isinstance(keywords, dict) else {}
    names = {label: label for label in _LABELS}
    for alias, target in aliases.items():
        if (isinstance(alias, str) and isinstance(target, str) and target in _LABELS
                and re.fullmatch(r"[a-z][a-z0-9_-]{1,47}", alias)):
            names.setdefault(alias, target)
    lookup = defaultdict(set)
    for theme, (_, words) in _THEMES.items():
        extra = keywords.get(theme)
        for word in words.split() + (extra[:64] if isinstance(extra, list) else []):
            if isinstance(word, str) and _WORD.fullmatch(word):
                lookup[word].add(theme)
    return names, lookup


def _open(path):
    db = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=.25)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def _origin(value):
    # First recorded session only. Repeated sightings of a fact cannot
    # turn one source into many, even when its sessions array is long.
    try:
        arr = json.loads(value)
        return session_identity(arr[0]) if isinstance(arr, list) and arr else None
    except (TypeError, ValueError, RecursionError):
        return None


def _scan(db):
    names, lookup = _vocabulary()
    columns = {c[1] for c in db.execute("PRAGMA table_info(facts)")}
    required = {"id", "domain", "fact_text"}
    if not required <= columns:
        raise sqlite3.OperationalError("Missing facts schema")
    fields = required | {"fact_key", "sessions", "first_seen", "is_inference",
                         "last_verified_at", "last_verification_result", "review_state",
                         "confidence_source", "conflict_with", "outcome", "training_excluded"}
    query = "SELECT " + ",".join(sorted(columns & fields)) + " FROM facts WHERE "
    counts = Counter(active=0, excluded=0, unmapped=0, unknown_origin=0, duplicates=0)
    sizes, topics, signals = Counter(), defaultdict(Counter), defaultdict(set)
    records, seen = {}, set()
    for row in db.execute(query + active_filter(columns) + " ORDER BY id"):
        counts["active"] += 1
        r = dict(row)
        text, name, key = r["fact_text"], r["domain"], r.get("fact_key", "")
        if (any(not isinstance(s, str) or has_credential(s) for s in (text, name, key))
                or not text.strip() or r.get("training_excluded") in (1, "1")
                or r.get("review_state") not in (None, "", "auto", "confirmed")
                or review_weight(r) != 1 or r.get("outcome") in ("refuted", "failed", "open_question")
                or (r.get("is_inference") in (1, "1")
                    and verification_status(r) not in ("passed", "human-checked"))):
            counts["excluded"] += 1
            continue
        domain = names.get(name.strip().lower())
        if not domain:
            counts["unmapped"] += 1
            continue
        # Ignore case, whitespace, addresses, paths and isolated numbers.
        words = _WORD.findall(text.lower())
        if not words:
            counts["excluded"] += 1
            continue
        signature = blake2s(" ".join(words).encode(), digest_size=16).digest()
        identity = (domain, signature)
        records[r["id"]] = (identity, parse_time(r.get("first_seen")))
        if identity in seen:
            counts["duplicates"] += 1
            continue
        seen.add(identity)
        sizes[domain] += 1
        origin = _origin(r.get("sessions"))
        if not origin:
            counts["unknown_origin"] += 1
            continue
        matches = defaultdict(set)
        for word in set(words).intersection(lookup):
            for theme in lookup[word]:
                if domain in _GENERIC or domain == _THEMES[theme][0]:
                    matches[theme].add(word)
        best = max(map(len, matches.values()), default=0)
        winners = [t for t, hits in matches.items() if len(hits) == best]
        if best < _THRESHOLDS["terms_per_fact"] or len(winners) != 1:
            continue
        topic = (domain, winners[0])
        topics[topic][origin] += 1
        signals[topic].update(matches[winners[0]])
    counts.update(distinct=sum(sizes.values()), domains=len(sizes))
    return counts, sizes, records, topics, signals


def _branches(sizes, topics, signals):
    by_source = defaultdict(list)
    for (source, theme), origins in topics.items():
        facts = sum(origins.values())
        top = max(origins.values()) / facts
        terms = len(signals[source, theme])
        if (sizes[source] < _THRESHOLDS["domain_facts"]
                or facts < _THRESHOLDS["theme_facts"]
                or len(origins) < _THRESHOLDS["theme_sessions"]
                or top > _THRESHOLDS["max_origin_share"]
                or terms < _THRESHOLDS["term_variety"]):
            continue
        parent = _THEMES[theme][0]
        target = next((d for d in (theme, parent) if d != source and sizes[d]), None)
        if not target and sizes[source] - facts < _THRESHOLDS["min_remainder"]:
            continue
        by_source[source].append({
            "action": "route_existing" if target else "branch",
            "source": source, "theme": theme, "target": target or theme,
            "facts": facts, "domain_facts": sizes[source], "sessions": len(origins),
            "largest_session_share": round(top, 4), "distinct_terms": terms,
        })
    return [item for source in sorted(by_source) for item in sorted(
        by_source[source], key=lambda r: (-r["sessions"], -r["facts"], r["theme"])
    )[:_THRESHOLDS["branches_per_source"]]]


def _exposure(db, hours, sizes, records):
    # A trace says which facts retrieval selected. Only a complete, linked
    # prompt hook can support a per-fact emission count. No prompt hash joins.
    now = time.time()
    window = min(hours, 168)
    cutoff = now - 3600 * window
    complete = """d.event='UserPromptSubmit' AND d.status IN ('ok', 'delivered') AND d.finished_at BETWEEN ? AND ?
                  AND d.clipped=0 AND d.selected_units>0 AND d.inline_units=d.selected_units"""
    total = db.execute("SELECT COUNT(*) FROM hook_deliveries d WHERE " + complete,
                       (cutoff, now)).fetchone()[0]
    rows = db.execute(f"""
        SELECT d.session_hash, t.ts, t.report
        FROM hook_deliveries d
        JOIN retrieval_traces t ON t.prompt_event_id=d.prompt_event_id
        WHERE {complete} AND t.ts BETWEEN ? AND ?
        GROUP BY d.prompt_event_id HAVING COUNT(*)=1
    """, (cutoff, now, cutoff, now))
    recipients = defaultdict(set)
    counts = Counter(full_prompts=total, traced_prompts=0, linked_prompts=0,
                     selected_slots=0, mapped_slots=0)
    for session, ts, report in rows:
        try:
            selected = json.loads(report)["selected"]
        except (TypeError, ValueError, KeyError, RecursionError):
            continue
        if not isinstance(selected, list):
            continue
        counts["traced_prompts"] += 1
        counts["selected_slots"] += len(selected)
        session = session_identity(session)
        if not session:
            continue
        before = counts["mapped_slots"]
        for item in selected:
            fid = item.get("id") if isinstance(item, dict) else None
            if type(fid) is not int or fid not in records:
                continue
            identity, first = records[fid]
            if first is not None and first.timestamp() > ts:
                continue
            recipients[session].add(identity)
            counts["mapped_slots"] += 1
        if before < counts["mapped_slots"]:
            counts["linked_prompts"] += 1

    pairs = sum(map(len, recipients.values()))
    trace_share = counts["traced_prompts"] / max(total, 1)
    coverage = counts["mapped_slots"] / max(1, counts["selected_slots"])
    ready = (counts["linked_prompts"] >= _THRESHOLDS["linked_prompts"]
             and len(recipients) >= _THRESHOLDS["recipient_sessions"]
             and pairs >= _THRESHOLDS["unique_session_facts"]
             and min(trace_share, coverage) >= _THRESHOLDS["min_coverage"])
    summary = dict(counts, status="ok" if ready else "insufficient", window_hours=window,
                   recipient_sessions=len(recipients), unique_session_facts=pairs,
                   mapped_share=round(coverage, 4), trace_share=round(trace_share, 4))
    if not ready:
        return summary, []

    # Equal weight per recipient session. A long chat repeating a claim
    # cannot create a spurious recommendation by itself.
    shares, reached = Counter(), Counter()
    for identities in recipients.values():
        for domain, count in Counter(d for d, _ in identities).items():
            shares[domain] += count / len(identities)
            reached[domain] += 1
    advice = []
    for domain, count in sizes.items():
        baseline = count / sum(sizes.values())
        actual = shares[domain] / len(recipients)
        if count < _THRESHOLDS["theme_facts"] or abs(actual - baseline) < _THRESHOLDS["share_gap"]:
            continue
        ratio = actual / baseline
        if ratio >= _THRESHOLDS["share_ratio"] and reached[domain] >= _THRESHOLDS["overrepresented_sessions"]:
            direction = "overrepresented"
        elif ratio <= 1 / _THRESHOLDS["share_ratio"]:
            direction = "underrepresented"
        else:
            continue
        advice.append(dict(domain=domain, direction=direction, domain_facts=count,
                           action="review_duplicates" if ratio > 1 else "test_recall",
                           recipient_sessions=reached[domain], corpus_share=round(baseline, 4),
                           emission_share=round(actual, 4), ratio=round(ratio, 4)))
    return summary, sorted(advice, key=lambda r: r["domain"])


def domain_advice(facts_path, telemetry_path, hours=168):
    """Return only aggregate diagnostics, bounded labels and suggested reviews."""
    if type(hours) is not int or not 1 <= hours <= 8760:
        raise ValueError("Choose a window of 1–8760 hours.")
    result = dict(schema="gaius.domains.v1", status="facts_unavailable", hours=hours,
                  thresholds=dict(_THRESHOLDS), corpus={}, branches=[], rebalance=[],
                  exposure={"status": "unavailable"})
    if facts_path is None:
        return result
    try:
        with closing(_open(facts_path)) as db:
            counts, sizes, records, topics, signals = _scan(db)
    except (sqlite3.Error, OSError):
        return result
    result.update(status="ok", corpus=dict(counts), branches=_branches(sizes, topics, signals))
    if telemetry_path is None:
        return result
    try:
        with closing(_open(telemetry_path)) as db:
            result["exposure"], result["rebalance"] = _exposure(db, hours, sizes, records)
    except (sqlite3.Error, OSError):
        pass
    return result


def cmd_domains(args):
    """Review possible domain splits and search coverage. Never changes routing or scores."""
    from gaius._core import DB_PATH
    from gaius.telemetry import _DB_PATH
    parser = argparse.ArgumentParser(prog="gaius domains", description=cmd_domains.__doc__)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--hours", type=int, default=168, help="Hook exposure window, up to seven days")
    opts = parser.parse_args(args)
    try:
        report = domain_advice(DB_PATH, _DB_PATH, opts.hours)
    except ValueError as exc:
        parser.error(str(exc))
    if opts.json:
        print(json.dumps(report, sort_keys=True, indent=2))
        return
    if report["status"] != "ok":
        print("Facts unavailable. No recommendations.")
        return
    print(f"Reviewed {report['corpus']['distinct']} distinct statements in known domains.")
    for r in report["branches"]:
        action = "Review routing to" if r["action"] == "route_existing" else "Consider branching to"
        print(f"{action} {r['target']} from {r['source']} for {r['theme']} "
              f"({r['facts']}/{r['domain_facts']} facts across {r['sessions']} sessions).")
    if not report["branches"]:
        print("No theme met the split criteria.")
    exposure = report["exposure"]
    print(f"Linked hook emission data is {exposure['status']}.")
    for r in report["rebalance"]:
        step = "Review duplicate results" if r["action"] == "review_duplicates" else "Test recall"
        print(f"{step} for {r['domain']}, which appears {r['direction']} "
              f"({r['emission_share']:.1%} of emissions, {r['corpus_share']:.1%} of facts).")
    print("Check demand and relevance on held-out queries before changing routing or rank.")
