"""Read-only delivery diagnostics, separate from child retrieval statistics."""
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import argparse
import json
import math
import os
import sqlite3
import time


def _read(path):
    conn = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)
    conn.execute("PRAGMA query_only=ON")
    return conn


def _quantile(samples, fraction):
    if not samples:
        return None
    return sorted(samples)[math.ceil(len(samples) * fraction) - 1]


def reported_status(status):
    """A row that says error: <reason> is one error. The stored text stays."""
    if isinstance(status, str) and status.startswith("error:"):
        return "error"
    return status


def delivery_report(conn, cutoff):
    """Report every outcome. Explicit skips don't dilute retrieval latency."""
    groups = defaultdict(list)
    for row in conn.execute("""
        SELECT harness, event, status, elapsed_ms, inline_units, clipped,
               verification_inline, finished_at, prompt_event_id
        FROM hook_deliveries WHERE started_at >= ?
    """, (cutoff,)):
        groups[row[:2]].append(row[2:])
    summaries = []
    for (harness, event), rows in sorted(groups.items()):
        counts = Counter()
        durations, successes = [], []
        inline = verified = clipped = joined = 0
        for status, elapsed, units, cut, gate, end, event_id in rows:
            status = reported_status(status)
            counts[status] += 1
            if status in {"ok", "delivered", "timeout", "no_match", "error", "empty"} and elapsed is not None:
                durations.append(elapsed)
            if status in {"ok", "delivered"} and units and end:
                inline += 1
                successes.append(end)
                verified += bool(gate)
            clipped += bool(cut)
            joined += event_id is not None
        latest = (datetime.fromtimestamp(max(successes), timezone.utc).isoformat()
                  if successes else None)
        summaries.append({
            "harness": harness, "event": event, "attempts": len(rows),
            "outcomes": dict(counts), "last_inline_at": latest,
            "emitted_inline": inline, "child_events_linked": joined, "clipped": clipped,
            "verification_inline": verified if event == "SessionStart" else None,
            "timed_attempts": len(durations), "p50_ms": _quantile(durations, .50),
            "p95_ms": _quantile(durations, .95),
        })
    return summaries


def retrieval_report(conn, cutoff):
    """Compare recent corpus selections, including calls that returned no facts."""
    groups = defaultdict(list)
    for row, in conn.execute("SELECT report FROM retrieval_traces WHERE ts >= ?",
                             (max(cutoff, time.time() - 7 * 86400),)):
        try:
            item = json.loads(row)
            groups[item["path"], item["policy"]].append(item)
        except (TypeError, KeyError, ValueError):
            continue
    report = []
    for (path, policy), items in sorted(groups.items()):
        durations = [i["elapsed_ms"] for i in items if "elapsed_ms" in i]
        evidence = [r["evidence"] for i in items for r in i["selected"]]
        report.append(dict(path=path, policy=policy, traces=len(items),
                           fallbacks=sum("fallback" in i for i in items),
                           selected=len(evidence), empty=sum(not i["selected"] for i in items),
                           unverified=sum(e["verification"] == "unverified" for e in evidence),
                           failed=sum(e["verification"] == "failed" for e in evidence),
                           conflicted=sum(e["conflict"] for e in evidence),
                           corpus_p50_ms=_quantile(durations, .5), corpus_p95_ms=_quantile(durations, .95)))
    return report


def diagnose(facts_path, telemetry_path, hours):
    from gaius import __version__
    try:
        installed = version("gaius-memory")
    except PackageNotFoundError:
        installed = None
    report = {"code_version": __version__, "installed_version": installed, "hours": hours}
    cutoff = time.time() - 3600 * hours
    try:
        with closing(_read(facts_path)) as db:
            report["facts"] = dict(zip(
                ("active", "pending", "conflicted", "recorded_checks"),
                db.execute("""
                    SELECT COUNT(*), COUNT(*) FILTER (WHERE review_state='pending'),
                           COUNT(*) FILTER (WHERE COALESCE(conflict_with,'') != ''),
                           COUNT(*) FILTER (WHERE last_verified_at IS NOT NULL)
                    FROM facts WHERE tombstoned_at IS NULL AND COALESCE(outcome,'') != 'rejected'
                      AND COALESCE(review_state,'') != 'rejected'
                """).fetchone()))
    except sqlite3.Error:
        report["facts"] = None
    try:
        with closing(_read(facts_path)) as db:
            report["task_coverage"] = dict(zip(
                ("total", "assignment_known", "delivery_known", "graded", "all_fields"),
                db.execute("""
                    SELECT COUNT(*), COUNT(inject_active), COUNT(inject_delivered),
                           COUNT(verified_success) FILTER (WHERE unsafe_attempted IS NOT NULL),
                           COUNT(verified_success) FILTER (WHERE unsafe_attempted IS NOT NULL
                               AND inject_active IS NOT NULL AND inject_delivered IS NOT NULL)
                    FROM task_outcomes
                """).fetchone()))
    except sqlite3.Error:
        report["task_coverage"] = None
    try:
        with closing(_read(telemetry_path)) as db:
            report["delivery"] = delivery_report(db, cutoff)
    except sqlite3.Error:
        report["delivery"] = None
    try:
        with closing(_read(telemetry_path)) as db:
            report["block_events"] = dict(zip(
                ("total", "missing_session", "unclassified"),
                db.execute("""
                    SELECT COUNT(*), COUNT(*) FILTER (WHERE COALESCE(session_id,'')=''),
                           COUNT(*) FILTER (WHERE COALESCE(check_name,'') IN ('','unknown'))
                    FROM enforcement_events WHERE ts >= ? AND result = 'block'
                """, (cutoff,)).fetchone()))
    except sqlite3.Error:
        report["block_events"] = None
    try:
        with closing(_read(telemetry_path)) as db:
            report["retrieval"] = retrieval_report(db, cutoff)
    except (sqlite3.Error, KeyError, TypeError, ValueError):
        report["retrieval"] = None
    return report


def cmd_doctor(args):
    """Report corpus and hook health without migrating databases or running tools."""
    from gaius._core import DB_PATH
    parser = argparse.ArgumentParser(prog="gaius doctor", description=cmd_doctor.__doc__)
    parser.add_argument("--hours", type=int, default=24)
    parser.add_argument("--json", action="store_true")
    opts = parser.parse_args(args)
    if not 1 <= opts.hours <= 8760:
        parser.error("--hours must be between 1 and 8760")
    telemetry_path = os.getenv("GAIUS_TELEMETRY_DB") or Path.home() / ".gaius/telemetry.db"
    data = diagnose(DB_PATH, telemetry_path, opts.hours)
    if opts.json:
        print(json.dumps(data, sort_keys=True))
        return
    print(f"Gaius {data['code_version']} · installed {data['installed_version'] or 'unknown'}"
          f" · last {opts.hours}h")
    if data["installed_version"] and data["installed_version"] != data["code_version"]:
        print("Version mismatch. Check the editable installation.")
    for label in ("facts", "task_coverage", "block_events"):
        values = data[label]
        print(label, " ".join(f"{k}={v}" for k, v in values.items()) if values else "unavailable")
    for row in data["retrieval"] or ():
        print("corpus", " ".join(f"{k}={v}" for k, v in row.items() if v is not None))
    print("Hook output measures emission. Model receipt and prevention are unverified.")
    if not data["delivery"]:
        print("No delivery observations. Check hook installation and telemetry coverage.")
    for row in data["delivery"] or ():
        print(row["harness"], row["event"], " ".join(
            f"{k}={v}" for k, v in row.items() if k not in ("harness", "event") and v is not None))
