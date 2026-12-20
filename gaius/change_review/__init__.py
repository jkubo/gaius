"""Keep up with the systems your AI agents build."""

import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
import sys
import time

from .changes import ScanError, discover, repository_root
from .config import MAX_BYTES, parse
from .memory import evidence, scope_names
from .practice import due_label, practice, report


def _parser(command):
    studying = command == "practice"
    description = ("Recall a committed setting and decide what it permits."
                   if studying else "Compare committed settings and find related Gaius mentions.")
    parser = argparse.ArgumentParser(prog="gaius " + command, description=description)
    parser.set_defaults(action=command)
    parser.add_argument("--repo", default=".", help="Local Git repository")
    parser.add_argument("--head", default="HEAD", help="Commit to study (default HEAD)")
    old = parser.add_mutually_exclusive_group()
    old.add_argument("--base", help="Compare from this commit (default first parent)")
    old.add_argument("--since", metavar="Nd", help="First-parent baseline N days ago")
    parser.add_argument("--path", dest="paths", action="append", default=[],
                        help="Restrict to a literal file or directory (repeatable)")
    parser.add_argument("--git-only", action="store_true", help="Skip local fact retrieval")
    parser.add_argument("--json", action="store_true",
                        help="Emit structured results" + (" (requires --report)" if studying else ""))
    if studying:
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--item", type=int, help="Choose the item number shown by gaius changes")
        mode.add_argument("--report", dest="action", action="store_const", const="report",
                          help="Show practice history without revealing answers")
    else:
        parser.add_argument("--review", dest="action", action="store_const", const="review",
                            help="Only show earlier-value mentions or snapshot mismatches")
        parser.add_argument("--observed", metavar="FILE",
                            help="Compare a caller-supplied resource snapshot (- for stdin)")
    return parser


def _snapshot(source):
    if source is None:
        return None
    try:
        if source == "-":
            data = sys.stdin.buffer.read(MAX_BYTES + 1)
        else:
            with open(source, "rb") as stream:
                data = stream.read(MAX_BYTES + 1)
        return parse(data)
    except (OSError, ValueError):
        raise ScanError("Cannot read the supplied YAML or JSON snapshot.") from None


def _observation(change, snapshot, addresses):
    if snapshot is None:
        return {"status": "not_supplied"}
    address = change.resource, change.path
    value = snapshot.get(address) if change.resource else None
    if not value or value.unit != change.new.unit:
        return {"status": "unmatched"}
    if addresses[address] > 1:
        return {"status": "ambiguous"}
    return {"status": "agrees" if value.amount == change.new.amount else "differs",
            "value": value.text}


def _references(rows, memory, change):
    if memory != "available":
        return f"Gaius {memory}."
    if not scope_names(change):
        return "No distinct scope for a Gaius lookup."
    if not rows:
        return "No matching Gaius mention."
    def describe(row):
        attrs = [row["mentions"], row["review"], row["verification"]]
        if row["first_seen"]:
            attrs.append("first seen " + row["first_seen"])
        for flag in ("inferred", "conflict"):
            if row[flag]:
                attrs.append(flag)
        return f"#{row['id']} ({', '.join(attrs)})"

    return "Gaius mentions " + ", ".join(map(describe, rows))


def _choose(requested, changes, states, hits):
    if not changes:
        raise ScanError("No supported changes in this selection.")
    if requested is not None:
        if not 1 <= requested <= len(changes):
            raise ScanError("Choose an item number from gaius changes.")
        return changes[requested - 1]
    now = time.time()

    def priority(i):
        due = states[i]["due"] or now
        previous = any(r["mentions"] == "previous" for r in hits.get(changes[i], []))
        return (due > now, not previous, due)

    return changes[min(range(len(changes)), key=priority)]


def _run(opts, db):
    start, tip, counts, changes = discover(
        opts.repo, base=opts.base, head=opts.head, since=opts.since, paths=opts.paths
    )
    action = opts.action
    if action in {"practice", "report"}:
        progress = Path.home() / ".gaius" / "practice.sqlite3"
        legacy = progress.with_name("gym.sqlite3")
        # Existing private preview users keep their timestamps and boxes.
        if not progress.exists() and not progress.is_symlink() and legacy.exists():
            progress = legacy
        if (progress.is_symlink() or progress.resolve() == db.resolve()
                or (progress.exists() and (not progress.is_file() or db.exists() and progress.samefile(db)))):
            raise ScanError("Learner history must be a separate regular file.")
        root = repository_root(opts.repo)
        states = report(progress, root, changes)

    memory, hits = "disabled", {}
    if action != "report" and not opts.git_only:
        if not db.exists():
            memory = "unavailable"
        else:
            memory = "available"
            hits = evidence(db, changes)

    if action == "practice":
        change = _choose(opts.item, changes, states, hits)
        practice(progress, root, change, start, tip,
                 _references(hits.get(change, []), memory, change))
        return

    snapshot = _snapshot(getattr(opts, "observed", None))
    if action == "review" and memory != "available" and snapshot is None:
        raise ScanError("Review needs an existing facts database or --observed snapshot.")
    unsupported_values = counts.pop("unsupported_values", 0)
    result = {"schema": "gaius.changes.v1", "action": action, "base": start, "head": tip,
              "unsupported_values": unsupported_values,
              "files": counts, "detected": len(changes), "memory": memory, "items": []}
    addresses = Counter((c.resource, c.path) for c in changes)
    observations = Counter(agrees=0, differs=0, unmatched=0, ambiguous=0)
    lines = [f"Git {start[:12]} -> {tip[:12]} | {len(changes)} changes | "
             f"{counts['compared']} files compared, {counts['skipped']} skipped, "
             f"{counts['unsupported']} unsupported | {unsupported_values} unsupported numeric settings"]
    for i, change in enumerate(changes):
        item = {"item": i + 1, "file": change.file, "resource": list(change.resource),
                "field": change.field}
        label = f"[{i+1}] {change.label}"
        if action == "report":
            state = states[i]
            item.update(state)
            lines.append(f"{label}\n  {state['attempts']} attempts, {state['misses']} misses, "
                         f"box {state['box']}, {due_label(state['due'])}")
        else:
            rows = hits.get(change, [])
            observation = _observation(change, snapshot, addresses)
            observations[observation["status"]] += 1
            candidate = any(r["mentions"] == "previous" for r in rows) or observation["status"] == "differs"
            if action == "review" and not candidate:
                continue
            item.update(previous=change.old.text, committed=change.new.text,
                        observed=observation, mentions=rows, review_candidate=candidate,
                        scoped=bool(scope_names(change)))
            observed = (f"snapshot {observation['value']} ({observation['status']})"
                        if "value" in observation else "snapshot " + observation["status"].replace("_", " "))
            lines.append(f"{label}\n  Git {change.old.text} -> {change.new.text} | {observed}\n"
                         f"  {_references(rows, memory, change)}")
        result["items"].append(item)
    if snapshot is not None:
        result["snapshot"] = dict(observations)
        lines.insert(1, "Snapshot | " + ", ".join(f"{n} {k}" for k, n in observations.items()))
    if action == "review":
        noun = "candidate" if len(result["items"]) == 1 else "candidates"
        lines.append(f"{len(result['items'])} review {noun}. Mentions alone cannot prove drift.")
    print(json.dumps(result, indent=2) if opts.json else "\n".join(lines))


def run(command, args):
    from gaius._core import DB_PATH
    parser = _parser(command)
    opts = parser.parse_args(args)
    if opts.action == "practice" and opts.json:
        parser.error("Use --report to display practice history as JSON.")
    try:
        _run(opts, DB_PATH)
    except ScanError as exc:
        parser.error(str(exc))
    except (OSError, sqlite3.Error):
        parser.error("Cannot read the facts database or access local practice history.")
