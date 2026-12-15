"""Periodic local Gaius diagnostics. Recording is explicit and bounded."""
import argparse
import ast
import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path

HOUR = 3600
RETENTION = 35 * 24 * HOUR
STALE_AFTER = 3 * HOUR


def _path():
    root = os.environ.get("XDG_STATE_HOME")
    directory = Path(root) if root and Path(root).is_absolute() else Path.home() / ".local/state"
    return directory / "gaius" / "health.db"


def _check_private(path):
    info = path.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_mode & 0o077
            or (hasattr(os, "getuid") and info.st_uid != os.getuid())):
        raise PermissionError("health database must be private")


def _history(path, now):
    if path.is_symlink():
        raise PermissionError("unexpected symlink")
    if not path.exists():
        return []
    _check_private(path)
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        rows = db.execute("""SELECT report FROM samples WHERE ts >= ? AND ts <= ?
                             ORDER BY ts DESC LIMIT 840""", (now - RETENTION, now))
        return list(reversed([json.loads(row[0]) for row in rows]))


def _save(path, report):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise PermissionError("unexpected symlink")
    if not path.exists():
        path.touch(mode=0o600, exist_ok=False)
    _check_private(path)
    now = report["ts"]
    with closing(sqlite3.connect(path, timeout=2)) as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS samples (
                      hour INTEGER PRIMARY KEY, ts REAL NOT NULL, report TEXT NOT NULL)""")
        db.execute("INSERT OR REPLACE INTO samples VALUES (?, ?, ?)",
                   (int(now // HOUR), now, json.dumps(report, separators=(",", ":"), allow_nan=False)))
        db.execute("DELETE FROM samples WHERE hour <= ? OR ts < ?",
                   (int(now // HOUR) - 840, now - RETENTION))


def code_metrics(package):
    """Track changes in concentration of code. A long function is a review cue."""
    files = sorted(package.rglob("*.py"))
    spans, sizes, failures = [], [], 0
    digest = hashlib.sha256()
    for file in files:
        name = file.relative_to(package).as_posix()
        try:
            raw = file.read_bytes()
            digest.update(name.encode() + b"\0" + hashlib.sha256(raw).digest())
            tree = ast.parse(raw)
        except (SyntaxError, OSError, ValueError, RecursionError):
            failures += 1
            continue
        sizes.append(len(raw.splitlines()))
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                spans.append((node.end_lineno - node.lineno + 1, name, node.name))
    return dict(revision=digest.hexdigest()[:16], files=len(files), lines=sum(sizes),
                unreadable=failures, functions=len(spans), long_functions=sum(n >= 150 for n, _, _ in spans),
                large_modules=sum(n >= 1500 for n in sizes),
                largest=[dict(lines=n, module=f, function=k) for n, f, k in sorted(spans, reverse=True)[:5]])


def _canary():
    """Exercise the real search API on a fixed memory-only database."""
    from gaius.search import RANKINGS, search_facts
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE facts (
            id INTEGER PRIMARY KEY, fact_key, fact_text, domain, review_state, tombstoned_at)""")
        db.executemany("INSERT INTO facts VALUES (?, ?, ?, 'ops', ?, ?)", [
            (1, "one", "quartz queue", "confirmed", None),
            (2, "two", "quartz queue", "rejected", None),
            (3, "three", "quartz queue", "confirmed", "2020-01-01"),
            (4, "four", "fruit counter", "auto", None),
        ])
        for mode in RANKINGS:
            for query, expected in (("quartz", [1]), ("unmatchedterm", [])):
                hits = search_facts(db, query, ranking=mode, graph=False, embed=None)
                if [h["fact"]["id"] for h in hits] != expected:
                    return False
    return True


def _drift(package, bin_dir):
    """Only compare private installed hooks when explicitly requested."""
    source = package.parent.parent / "hooks"
    paths = {name: source / name for name in (
        "gaius-hook-emit", "gaius-inject-session-start", "gaius-inject-prompt",
        "gaius-inject-grok", "gaius-egress-guard")}
    paths["gaius_hook_observer.py"] = package / "hook_observer.py"
    stale = []
    for name, original in paths.items():
        try:
            dest = bin_dir / name
            if original.read_bytes() == dest.read_bytes() and (
                    name.endswith(".py") or os.access(dest, os.X_OK)):
                continue
        except OSError:
            pass
        stale.append(name)
    return stale


def _alerts(report, history, managed):
    from gaius.health import assessment
    alerts = assessment(report, history)

    def add(code, severity, message):
        alerts.append(dict(code=code, severity=severity, message=message))

    code = report["code"]
    if code["unreadable"] or not code["files"]:
        add("source_unreadable", "critical", "Source files failed to read or parse. Check the installation.")
    if not report["canary"]:
        add("search_canary", "critical", "Synthetic retrieval check failed. Inspect the installed search code.")
    if managed and report["worker"]["state"] != "warm":
        add("rankd_unavailable", "warning", "Check the local ranking service. Direct retrieval is available.")
    if report.get("drift"):
        add("hook_drift", "warning", "Installed hooks differ from this checkout. Check the deployment.")
    if report["domains"].get("status") != "ok":
        add("advice_unavailable", "info", "Domain suggestions are unavailable.")
    if history:
        if report["ts"] - history[-1]["ts"] > STALE_AFTER:
            add("monitor_gap", "warning", "More than three hours elapsed since the last check. Check timer or host uptime.")
        baseline = history[0].get("code") or {}
        for field, floor in (("long_functions", 3), ("large_modules", 2)):
            old = baseline.get(field)
            if old is not None and code[field] - old >= max(floor, old * .20):
                add("growth_" + field, "warning",
                    f"{field} grew from {old} to {code[field]} since the oldest retained sample. Review the largest functions.")
    return alerts


def collect(history, managed=False):
    from gaius import _core, telemetry
    from gaius.domain_advice import domain_advice
    from gaius.health import sample
    package = Path(__file__).resolve().parent
    report = sample(_core.DB_PATH, telemetry._DB_PATH, hours=24)
    report.update(schema="gaius.monitor.v1", code=code_metrics(package),
                  drift=_drift(package, Path.home() / ".local/bin") if managed else None)
    try:
        report["canary"] = _canary()
    except Exception:
        report["canary"] = False
    try:
        report["domains"] = domain_advice(_core.DB_PATH, telemetry._DB_PATH, hours=168)
    except Exception:
        report["domains"] = {"status": "unavailable"}
    report["alerts"] = _alerts(report, history, managed)
    return report


def _validate_saved(report, now):
    """Reject incomplete saved samples before displaying or comparing them."""
    from gaius.health import _number
    if (not isinstance(report, dict) or report.get("schema") != "gaius.monitor.v1"
            or not _number(report.get("ts"), now) or report["ts"] < now - RETENTION
            or type(report["canary"]) is not bool
            or report["worker"]["state"] not in ("warm", "offline", "unavailable")
            or not _number(report["code"]["long_functions"])
            or not _number(report["code"]["large_modules"])):
        raise ValueError("invalid sample")
    domains = report["domains"]
    if (not isinstance(domains, dict)
            or domains.get("status") not in ("ok", "facts_unavailable", "unavailable")
            or not isinstance(domains.get("branches", []), list)
            or not isinstance(domains.get("rebalance", []), list)):
        raise ValueError("invalid domain summary")
    delivery = report["delivery"]
    if delivery is not None and (not isinstance(delivery, list) or any(
            not isinstance(row["harness"], str) or not isinstance(row["event"], str)
            or not _number(row["eligible"])
            or (row["p95_ms"] is not None and not _number(row["p95_ms"]))
            or (row["timeout_rate"] is not None and not _number(row["timeout_rate"], 1))
            for row in delivery)):
        raise ValueError("invalid delivery summary")
    if not isinstance(report["alerts"], list) or any(
            alert["severity"] not in ("info", "warning", "critical")
            or not isinstance(alert["code"], str) or not isinstance(alert["message"], str)
            for alert in report["alerts"]):
        raise ValueError("invalid alerts")


def _attention(report):
    return {a["code"] + ":" + a["severity"] for a in report.get("alerts", [])
            if a["severity"] in ("warning", "critical")}


def _notify(report, previous):
    current = _attention(report)
    old = _attention(previous)
    if not (current - old or (old and not current)):
        return
    text = "New warnings. Run gaius monitor --latest." if current else "Previous warnings cleared."
    try:
        subprocess.run(["/usr/bin/notify-send", "--app-name=Gaius", "Gaius monitoring", text],
                       timeout=3, check=True, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        print("Gaius desktop notification unavailable.", file=sys.stderr)


def _show(report):
    from datetime import datetime, timezone
    stamp = datetime.fromtimestamp(report["ts"], timezone.utc).isoformat(timespec="seconds")
    c, domains = report["code"], report["domains"]
    print(f"{stamp}  search={'pass' if report['canary'] else 'FAIL'}  "
          f"rankd={report['worker']['state']}  long_functions={c['long_functions']}  "
          f"branch_suggestions={len(domains.get('branches', []))}  "
          f"rebalance_suggestions={len(domains.get('rebalance', []))}")
    for row in report["delivery"] or ():
        print(f"  {row['harness']} {row['event']} eligible={row['eligible']} p95_ms={row['p95_ms']}"
              f" timeout_rate={row['timeout_rate']}")
    for alert in report["alerts"]:
        print(f"  {alert['severity']} {alert['code']}  {alert['message']}")


def cmd_monitor(args):
    """Inspect one sample or retain an hourly local trend. Never change routing."""
    parser = argparse.ArgumentParser(prog="gaius monitor", description=cmd_monitor.__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--record", action="store_true", help="Persist one private report per UTC hour")
    source.add_argument("--latest", action="store_true", help="Show the last saved sample")
    source.add_argument("--history", type=int, choices=range(1, 841), metavar="N",
                        help="Show the last N recorded samples (up to 840)")
    parser.add_argument("--managed", action="store_true", help="Expect an installed hook suite and warm rankd")
    parser.add_argument("--notify", action="store_true", help="Local desktop notice on warning transitions")
    parser.add_argument("--check", action="store_true", help="Exit 1 for warnings or critical findings")
    parser.add_argument("--json", action="store_true")
    opts = parser.parse_args(args)
    if opts.notify and not opts.record:
        parser.error("--notify requires --record")
    try:
        path, now = _path(), time.time()
        history = _history(path, now)
        for saved in history:
            _validate_saved(saved, now)
        if opts.latest or opts.history:
            if not history:
                print("null" if opts.json else "No recorded sample.")
                return 2
            reports = history[-(opts.history or 1):]
            if now - reports[-1]["ts"] > STALE_AFTER:
                reports[-1]["alerts"].append(dict(code="stale", severity="warning",
                                                  message="Sample is over three hours old. Check the timer."))
        else:
            reports = [collect(history, opts.managed)]
        if opts.record:
            _save(path, reports[0])
            if opts.notify:
                _notify(reports[0], history[-1] if history else {})
        if opts.json:
            print(json.dumps(reports if opts.history else reports[-1], allow_nan=False, sort_keys=True))
        else:
            for report in reports:
                _show(report)
        return int(opts.check and bool(_attention(reports[-1])))
    except (OSError, ValueError, sqlite3.Error, KeyError, TypeError, RecursionError):
        print("Gaius monitor could not read or record a valid sample.", file=sys.stderr)
        return 2
