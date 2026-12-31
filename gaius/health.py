"""Local monitoring samples and assessments. See docs/health-signals.md.

This module never persists data. Only fixed labels, counts, times and rates
leave the sampler. A trace describes what the child selected. Parent hook
timings include failures that never produced a trace.
"""
from collections import Counter, defaultdict
from contextlib import closing
import json
import math
import sqlite3
import time

from gaius import doctor
from gaius.harness_names import HARNESSES as _HARNESSES

_EVENTS = ("SessionStart", "UserPromptSubmit")
_SKIPS = {"short", "command", "slash", "dedup", "resume", "disabled"}
_ERRORS = {"unavailable", "missing_session", "error"}
_FALLBACKS = ("stale", "changed", "worker_error", "incompatible", "unavailable")
_STAGES = ("corpus", "embedding", "memory", "other")
_SECTIONS = {
    "facts": ("active", "pending", "conflicted", "recorded_checks"),
    "task_coverage": ("total", "assignment_known", "delivery_known", "graded", "all_fields"),
    "block_events": ("total", "missing_session", "unclassified"),
}
_READ_ERRORS = (sqlite3.Error, OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError)


def _number(value, ceiling=10**15):
    return type(value) in (int, float) and 0 <= value <= ceiling and math.isfinite(value)


def _rate(num, denominator):
    return round(num / denominator, 6) if denominator else None


def _quantiles(values):
    return dict(n=len(values), p50_ms=doctor._quantile(values, .50), p95_ms=doctor._quantile(values, .95))


def _worker():
    """Use the existing same-user status protocol, never a command or raw response."""
    try:
        from gaius.rankd import _request
        status = _request({"status": True})
        if status.get("state") in ("warm", "unavailable"):
            return dict(state=status["state"], **{
                key: status[key] if type(status.get(key)) is int and _number(status[key]) else None
                for key in ("hits", "loads", "entries")})
    except (AttributeError, ImportError, *_READ_ERRORS):
        pass
    return dict(state="offline", hits=None, loads=None, entries=None)


def _traces(db, begin, end, stages):
    """Bound the scan to the same seven days and 1,000 records as record_trace."""
    from gaius.context_policy import FILTERS, LIMITS, trace_policy

    rows = db.execute("""
        SELECT prompt_event_id, ts, CASE WHEN length(report)<=65536 THEN report END
          FROM retrieval_traces WHERE ts > ? AND ts <= ? ORDER BY ts DESC LIMIT 1000
    """, (max(begin, end - 7 * 86400), end))
    times, by_event = [], {}
    counts = Counter()
    policies = {name: dict(completed=0, empty=0, selected=0, excluded=dict.fromkeys(FILTERS, 0))
                for name in LIMITS}
    for ident, ts, raw in rows:
        try:
            report = json.loads(raw)
            path, selected = report["path"], report["selected"]
            if (type(ident) is not int or not _number(ts)
                    or path not in ("warm", "direct", "unavailable", "disabled")
                    or not isinstance(selected, list) or len(selected) > 8
                    or any(not isinstance(item, dict) for item in selected)):
                raise ValueError
            policy, _ = trace_policy(report)
        except (ValueError, TypeError, KeyError, RecursionError):
            counts["invalid"] += 1
            continue
        counts[path] += 1
        times.append(ts)
        by_event[ident] = None
        if path == "disabled":
            continue
        fallback = report.get("fallback")
        if fallback and path != "warm":
            counts["fallbacks"] += 1
            counts["fallback_" + (fallback if fallback in _FALLBACKS else "other")] += 1
        if path == "unavailable":
            continue
        counts["empty"] += not selected
        counts["selected"] += len(selected)
        group = policies[policy]
        group["completed"] += 1
        group["empty"] += not selected
        group["selected"] += len(selected)
        reasons = report.get("counts")
        if isinstance(reasons, dict):
            for key in FILTERS:
                value = reasons.get(key)
                if type(value) is int and 0 <= value <= 10**9:
                    group["excluded"][key] += value
        counts["semantic_unavailable"] += report.get("semantic") == "unavailable"
        counts["semantic_requested"] += report.get("semantic") in ("available", "unavailable")
        for item in selected:
            e = item.get("evidence")
            e = e if isinstance(e, dict) else {}
            verification = e.get("verification")
            failed, conflict = verification == "failed", e.get("conflict") is True
            counts["failed"] += failed
            counts["conflicted"] += conflict
            counts["at_risk"] += failed or conflict
            counts["unverified"] += verification not in ("passed", "human-checked", "failed")
            for name in ("sessions", "agents", "model_families"):
                counts["multiple_" + name] += _number(e.get(name)) and e[name] >= 2
        durations = dict(corpus=report.get("elapsed_ms"), embedding=report.get("embedding_ms"),
                         memory=report.get("memory_ms"))
        durations = {k: v for k, v in durations.items() if _number(v, 86400000)}
        for name, value in durations.items():
            if name != "embedding" or report.get("semantic") != "disabled":
                stages[name].append(value)
        if "corpus" in durations:
            stages[path].append(durations["corpus"])
        if len(durations) == 3:
            by_event[ident] = durations

    completed = counts["warm"] + counts["direct"]
    attempts = counts["warm"] + counts["fallbacks"]
    metrics = {k: counts[k] for k in (
        "warm", "direct", "unavailable", "disabled", "invalid", "empty", "fallbacks", "selected",
        "unverified", "failed", "conflicted", "at_risk", "multiple_sessions", "multiple_agents",
        "multiple_model_families", "semantic_requested", "semantic_unavailable")}
    metrics.update(context_policies=policies,
                   traces=len(times), first_ts=min(times, default=None), last_ts=max(times, default=None),
                   eligible=completed + counts["unavailable"], completed=completed,
                   empty_rate=_rate(counts["empty"], completed), worker_attempts=attempts,
                   unavailable_rate=_rate(counts["unavailable"], completed + counts["unavailable"]),
                   fallback_reasons={k: counts["fallback_" + k] for k in (*_FALLBACKS, "other")},
                   fallback_rate=_rate(counts["fallbacks"], attempts),
                   semantic_unavailable_rate=_rate(counts["semantic_unavailable"], counts["semantic_requested"]),
                   prompt_events=None, traced_prompts=None, trace_coverage=None)
    metrics["conflict_rate"] = _rate(counts["conflicted"], counts["selected"])
    for key in ("unverified", "failed", "multiple_sessions", "multiple_agents", "multiple_model_families"):
        metrics[key + "_rate"] = _rate(counts[key], counts["selected"])
    try:
        total = linked = 0
        for (ident,) in db.execute("""
            SELECT id FROM prompt_events WHERE ts > ? AND ts <= ?
                AND (skip_reason IS NULL OR skip_reason='no_match')
        """, (begin, end)):
            total += 1
            linked += ident in by_event
        metrics.update(prompt_events=total, traced_prompts=linked, trace_coverage=_rate(linked, total))
    except sqlite3.Error:
        pass
    return metrics, by_event


def _delivery(db, begin, end, by_event, stages):
    """An unfinished attempt has a one-minute grace period before being counted."""
    grouped, timed = defaultdict(Counter), defaultdict(list)
    paired = Counter()
    rows = db.execute("""
        SELECT harness, event, status, started_at, finished_at, elapsed_ms, inline_units, clipped,
               prompt_event_id FROM hook_deliveries WHERE started_at > ? AND started_at <= ?
    """, (begin, end))
    for harness, event, status, start, finish, elapsed, inline, clip, ident in rows:
        status = doctor.reported_status(status)
        key = (harness if harness in _HARNESSES else "other", event if event in _EVENTS else "other")
        c = grouped[key]
        c["attempts"] += 1
        if status in _SKIPS:
            c["skipped"] += 1
            continue
        if status == "started":
            if not _number(start) or end - start < 60:
                c["pending"] += 1
                continue
            c["interrupted"] += 1
        elif status in _ERRORS:
            c["errors"] += 1
        elif status in ("ok", "timeout", "no_match", "empty"):
            c[status] += 1
        elif status == "delivered":
            pass
        else:
            c["unknown"] += 1
            continue
        c["eligible"] += 1
        c["clipped"] += clip == 1
        c["emitted_inline"] += status in ("ok", "delivered") and _number(inline) and inline > 0 and _number(finish)
        c["linked"] += type(ident) is int and ident > 0
        c["trace_linked"] += ident in by_event
        if not _number(elapsed, 86400000):
            continue
        timed[key].append(elapsed)
        # Only compare stages measured on the same, completed prompt. Include a
        # child at most once, even if legacy parent linkage has duplicates.
        if event != "UserPromptSubmit" or status not in ("ok", "delivered", "no_match"):
            continue
        parts = by_event.get(ident)
        if not parts or sum(parts.values()) > elapsed + 1:
            continue
        by_event[ident] = None
        other = max(0, elapsed - sum(parts.values()))
        stages["other"].append(round(other, 2))
        paired["n"] += 1
        if elapsed >= 4000:
            paired["slow"] += 1
            for name, duration in dict(parts, other=other).items():
                paired[name] += duration > elapsed / 2

    groups = []
    for (harness, event), c in sorted(grouped.items()):
        q = _quantiles(timed[harness, event])
        n = c["eligible"]
        row = {k: c[k] for k in (
            "attempts", "eligible", "skipped", "pending", "unknown", "interrupted", "ok", "timeout",
            "errors", "empty", "no_match", "emitted_inline", "clipped", "linked", "trace_linked")}
        row.update(harness=harness, event=event, timed_attempts=q["n"], p50_ms=q["p50_ms"],
                   p95_ms=q["p95_ms"], timeout_rate=_rate(c["timeout"], n),
                   error_rate=_rate(c["errors"] + c["interrupted"], n),
                   clip_rate=_rate(c["clipped"], n), linked_rate=_rate(c["linked"], n),
                   trace_linked_rate=_rate(c["trace_linked"], n),
                   inline_rate=_rate(c["emitted_inline"], n), empty_rate=_rate(c["empty"], n))
        groups.append(row)
    return groups, {k: paired[k] for k in ("n", "slow", *_STAGES)}


def sample(facts_path, telemetry_path, hours=24):
    """Produce a bounded report for (ts - hours, ts]. Missing sections are null."""
    if not _number(hours, 8760) or not hours:
        raise ValueError("hours must be positive and no more than 8760")
    end = time.time()
    begin = end - hours * 3600
    try:
        existing = doctor.diagnose(facts_path, telemetry_path, hours)
    except _READ_ERRORS:
        existing = {}
    report = dict(ts=end, hours=hours, worker=_worker(), delivery=None, retrieval=None, attribution=None)
    for key, fields in _SECTIONS.items():
        part = existing.get(key)
        report[key] = ({field: part[field] for field in fields}
                       if part and all(_number(part.get(f)) for f in fields) else None)
    stages = {k: [] for k in (*_STAGES, "direct", "warm")}
    try:
        with closing(doctor._read(telemetry_path)) as db:
            db.execute("BEGIN")
            by_event = {}
            try:
                report["retrieval"], by_event = _traces(db, begin, end, stages)
            except _READ_ERRORS:
                pass
            try:
                report["delivery"], report["attribution"] = _delivery(db, begin, end, by_event, stages)
            except _READ_ERRORS:
                pass
    except _READ_ERRORS:
        pass
    report["stages"] = {k: _quantiles(v) for k, v in stages.items()}
    return report


def _sustained(report, history):
    """Three independent daily windows. Hourly snapshots overlap for 23 hours."""
    if report.get("hours") != 24 or not _number(report.get("ts")):
        return None
    days = [report]
    for past in reversed(history):
        if not isinstance(past, dict) or past.get("hours") != 24 or not _number(past.get("ts")):
            continue
        gap = days[-1]["ts"] - past["ts"]
        if gap < 86400:
            continue
        if gap > 26 * 3600:
            return None
        days.append(past)
        if len(days) == 3:
            break
    if len(days) != 3:
        return None
    for stage in _STAGES:
        for day in days:
            a = day.get("attribution")
            if not isinstance(a, dict) or not all(_number(a.get(k)) for k in ("n", "slow", stage)):
                break
            if not (a["n"] >= 30 and max(5, .05 * a["n"]) <= a["slow"] <= a["n"]
                    and .6 * a["slow"] <= a[stage] <= a["slow"]):
                break
        else:
            return stage
    return None


def assessment(report, history):
    """Generate local advice using only counts and known labels."""
    signals = []

    def add(code, severity, message):
        signals.append(dict(code=code, severity=severity, message=message))

    if report.get("facts") is None:
        add("facts_unavailable", "warning", "Check read access and the facts database schema.")
    if not report.get("delivery"):
        add("no_delivery", "info", "No hook observations. Check the hook installation and observer.")
    for row in report.get("delivery") or ():
        if not isinstance(row, dict):
            continue
        h, event = row.get("harness"), row.get("event")
        label = f"{h} {event}" if h in _HARNESSES and event in _EVENTS else "Other hooks"
        n = row.get("eligible")
        if not _number(n) or n < 20:
            continue
        for field, limit, code, action in (
            ("timeout_rate", .05, "timeouts", "Inspect hook timing and the child timeout."),
            ("error_rate", .05, "errors", "Check CLI availability and interrupted hooks."),
            ("clip_rate", .10, "clipping", "Review the context budget and clipping."),
        ):
            rate = row.get(field)
            if _number(rate, 1) and rate >= limit:
                severity = "critical" if rate >= .2 and code != "clipping" else "warning"
                add(code, severity, f"{label} reached {rate:.1%} {code} over {n} eligible attempts. {action}")
        if (event == "UserPromptSubmit" and _number(row.get("timed_attempts")) and row["timed_attempts"] >= 20
                and _number(row.get("p95_ms")) and row["p95_ms"] >= 6000):
            add("prompt_latency", "warning", f"{label} p95 reached {row['p95_ms']} ms over "
                f"{row['timed_attempts']} timings. Inspect the stage breakdown before changing the timeout.")

    r = report.get("retrieval")
    if not isinstance(r, dict) or not r.get("traces"):
        add("no_traces", "info", "No usable traces. Check local tracing, installation and retention.")
    else:
        for total, metric, threshold, code, severity, action in (
            ("prompt_events", "trace_coverage", .8, "trace_coverage", "info", "Check trace retention and recording."),
            ("eligible", "unavailable_rate", .05, "corpus_unavailable", "warning", "Inspect database access and migrations."),
            ("worker_attempts", "fallback_rate", .2, "rank_fallback", "warning", "Inspect rankd status and refresh frequency."),
            ("semantic_requested", "semantic_unavailable_rate", .2, "embedding_unavailable", "warning", "Check the embedding service."),
            ("selected", "unverified_rate", .8, "unverified", "info", "Review frequently selected claims against dated evidence."),
            ("completed", "empty_rate", .9, "empty", "info", "Inspect policy, deduplication and relevance before changing thresholds."),
        ):
            n, rate = r.get(total), r.get(metric)
            if (_number(n) and n >= 20 and _number(rate, 1)
                    and (rate < threshold if code == "trace_coverage" else rate >= threshold)):
                add(code, severity, f"{metric.replace('_', ' ').capitalize()} was {rate:.1%} over {n} observations. {action}")
        if _number(r.get("at_risk")) and r["at_risk"]:
            add("evidence_risk", "warning", f"{r['at_risk']} selected facts had conflicts or failed checks. "
                "Review the affected traces and consider the uncontested policy.")
    stage = _sustained(report, history or ())
    if stage:
        advice = {
            "corpus": "Profile ranking CPU, SQLite waits and cache refreshes. Consider a language change only for measured CPU bottlenecks.",
            "embedding": "Inspect embedding service latency and model availability.",
            "memory": "Profile note scanning, vector cache misses and note embedding requests.",
            "other": "Measure hook startup, subprocess waits and additional work outside retrieval.",
        }
        add("profile_" + stage, "warning", "In each of three disjoint days, at least 30 linked prompts "
            "included at least five slow requests, with the same stage dominating 60% or more. " + advice[stage])
    return signals
