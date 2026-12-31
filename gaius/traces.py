"""Local, bounded explanations for corpus ranking. No query, text or identifiers of sessions."""
import argparse
import json
import math
import os
import sqlite3
import time
from contextlib import closing

from gaius.evidence import evidence_summary


def record_trace(event_id, audit, selected):
    """Best effort only. Retain at most 1,000 events for seven days."""
    if not event_id or os.getenv("GAIUS_TRACE") == "0":
        return
    try:
        from gaius.telemetry import _get_conn
        rows = [{
            "id": item["entry"]["fact_id"],
            "evidence": evidence_summary(item["entry"]["fact"]),
            **({"match": item["strength"]} if item.get("strength") else {}),
            **{k: item[k] for k in ("score", "tokens", "priority", "signals")},
        } for item in selected]
        report = json.dumps(dict(audit, selected=rows), allow_nan=False, separators=(",", ":"))
        now = time.time()
        with _get_conn() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS retrieval_traces (
                prompt_event_id INTEGER PRIMARY KEY, ts REAL NOT NULL, report TEXT NOT NULL)""")
            db.execute("INSERT INTO retrieval_traces VALUES (?, ?, ?)", (event_id, now, report))
            db.execute("""DELETE FROM retrieval_traces WHERE ts < ? OR prompt_event_id <=
                (SELECT prompt_event_id FROM retrieval_traces
                 ORDER BY prompt_event_id DESC LIMIT 1 OFFSET 1000)""", (now - 7 * 86400,))
    except Exception:
        pass  # Diagnostics must not affect delivery or other telemetry.


def read_trace(path, event_id=None):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("""SELECT t.prompt_event_id, t.ts, t.report, p.tokens_used,
                            p.entries_injected, p.memory_files_injected
                            FROM retrieval_traces t JOIN prompt_events p ON p.id = t.prompt_event_id
                            WHERE t.ts >= ? AND (? IS NULL OR t.prompt_event_id = ?)
                            ORDER BY t.prompt_event_id DESC LIMIT 1""",
                         (time.time() - 7 * 86400, event_id, event_id)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["schema"] = "gaius.inject.explain.v1"
        result["corpus"] = json.loads(result.pop("report"))
        if not isinstance(result["corpus"], dict):
            return None
        try:
            delivery = db.execute("""SELECT harness, event, elapsed_ms, status,
                                     selected_units, inline_units, context_units, clipped
                                     FROM hook_deliveries WHERE prompt_event_id = ? LIMIT 1""",
                                  (row["prompt_event_id"],)).fetchone()
        except sqlite3.Error:
            delivery = None
        result["delivery"] = dict(delivery) if delivery else None
        return result


def _format_trace(result):
    """Render the entire trace before printing so a bad row cannot leave a partial explanation."""
    c = result["corpus"]
    if not isinstance(c["counts"], dict) or not isinstance(c["selected"], list):
        raise ValueError("invalid trace collections")
    from gaius.context_policy import trace_policy
    context, limit = trace_policy(c)
    lines = [
        f"Event {result['prompt_event_id']}   {c['path']}   {c['policy']}   "
        f"context={context} limit={limit} controls={c.get('control_count', 0)}   "
        f"{c.get('elapsed_ms', 0)} ms corpus time   {c['budget']} tokens available",
        "  ".join(f"{k}={v}" for k, v in sorted(c["counts"].items())),
    ]
    for item in c["selected"]:
        s, e = item["signals"], item["evidence"]
        metrics = (item["score"], item["priority"], s["tfidf"], s["bm25"])
        if s["cosine"] is not None:
            metrics += (s["cosine"],)
        if (type(item["id"]) is not int or type(item["tokens"]) is not int
                or not all(type(x) in (int, float) and math.isfinite(x) for x in metrics)):
            raise ValueError("invalid trace metric")
        lines.append(f"#{item['id']}   {item['score']:.4g} / {item['tokens']} = {item['priority']:.4g}   "
                     f"tfidf={s['tfidf']:.4g} bm25={s['bm25']:.4g} cosine={s['cosine']}   "
                     f"{e['verification']} review={e['review']} conflict={e['conflict']}"
                     + (f" match={item['match']}" if item.get("match") in ("partial", "strong") else ""))
    d = result["delivery"]
    if d:
        lines.append(f"Hook {d['harness']} {d['status']}   {d['elapsed_ms']} ms   clipped={d['clipped']}")
    else:
        lines.append("No linked hook delivery.")
    return "\n".join(lines)


def cmd_explain(args):
    """Explain a recorded inject event without rerunning retrieval."""
    from gaius.telemetry import _DB_PATH
    parser = argparse.ArgumentParser(prog="gaius explain", description=cmd_explain.__doc__)
    parser.add_argument("--event-id", type=int, help="prompt event number (default latest trace)")
    parser.add_argument("--json", action="store_true")
    opts = parser.parse_args(args)
    try:
        result = read_trace(_DB_PATH, opts.event_id)
        if result is not None:
            # Smaller historical reports remain readable as JSON.
            output = (json.dumps(result, indent=2, sort_keys=True, allow_nan=False)
                      if opts.json else _format_trace(result))
    except (sqlite3.Error, KeyError, TypeError, ValueError, OSError, OverflowError, RecursionError):
        result = None
    if result is None:
        print("null" if opts.json else "No matching local trace available.")
        return 1
    print(output)
    return 0
