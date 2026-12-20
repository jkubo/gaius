"""Local learner state is separate from the evidence being studied."""

from contextlib import closing
from datetime import datetime, timezone
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from gaius.leitner import grade

from .changes import ScanError
from .config import field_kind, quantity, words


_NUMBER = r"(?:[0-9]{1,12}(?:\.[0-9]{1,9})?|\.[0-9]{1,9})"
_TIME = re.compile(rf"({_NUMBER})\s*([a-zA-Z]+)\s*")
_DURATIONS = {"millisecond": "ms", "second": "s", "minute": "m", "hour": "h",
              "day": "d", "week": "w", "sec": "s", "min": "m", "hr": "h"}


def _answer(field, text):
    """Read human answers separately from the strict manifest grammar."""
    if len(text) > 96:
        return None
    if value := quantity(field, text):
        return value.quantity
    kind = field_kind(field)
    if kind == "ms":
        total, start, previous = 0, 0, None
        for part in _TIME.finditer(text):
            unit = part[2].lower()
            suffix = _DURATIONS.get(unit.removesuffix("s"), unit)
            scale = quantity(field, "1" + suffix)
            if not scale or part.start() != start or (previous and scale.amount >= previous):
                return None
            total += Fraction(part[1]) * scale.amount
            start, previous = part.end(), scale.amount
        return (kind, total) if start and start == len(text) else None
    if kind == "millicores":
        match = re.fullmatch(rf"({_NUMBER})\s*(m|(?i:millicores?|cores?))?", text)
        if match:
            milli = (match[2] or "").lower().startswith("m")
            return kind, Fraction(match[1]) * (1 if milli else 1000)
    if kind == "bytes":
        match = re.fullmatch(rf"({_NUMBER})\s*([kmgt]i?)(b?)", text, re.I | re.ASCII)
        # A trailing B disambiguates informal spellings such as "1 gb".
        # Never interpret a bare "m" as megabytes.
        if match and (match[3] or match[2] not in {"m", "g", "t"}):
            unit = match[2].capitalize()
            scale = quantity(field, "1" + ("k" if unit == "K" else unit))
            return kind, Fraction(match[1]) * scale.amount
    return None


def _item(repo, change):
    # History follows this particular problem, not a mutable question or a fact ID.
    identity = ["gym.v1", str(Path(repo).resolve()), change.file, change.resource,
                change.path, change.old.quantity, change.new.quantity]
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()


def _challenge(change):
    """Choose a requirement the two revisions answer differently."""
    low, high = sorted((change.old.amount, change.new.amount))
    unit = change.new.unit
    scales = {"ms": [(86_400_000, "d"), (3_600_000, "h"), (60_000, "m"), (1000, "s")],
              "bytes": [(1024**3, "Gi"), (1024**2, "Mi"), (1024, "Ki")],
              "millicores": [(1000, "")]}
    fallback = {"ms": "ms", "bytes": " bytes", "millicores": "m", "count": ""}
    for scale, suffix in [*scales.get(unit, []), (1, fallback[unit])]:
        if high - low >= scale:
            target = max(low // scale + 1, (low + high) // (2 * scale))
            break
    amount = f"{target}{suffix}"
    field = words(change.path[-1])
    meets_minimum = change.new.amount >= target * scale
    expected = meets_minimum
    if unit == "ms" and "retention" in field and "backup" in change.field.lower():
        question = f"A restore needs data {amount} old. Is that within the committed retention window?"
        caution = "Check the running policy, available backups and a restore test before promising recovery."
    elif field == ["replicas"]:
        if target == 1:
            question = "If the last pod fails, does this desired count call for any replacement?"
        else:
            question = (f"Assume every desired replica is ready. If one fails, could at least "
                        f"{target - 1} keep serving before replacement?")
        caution = "Check the controller, autoscaling and ready replicas before predicting availability."
    elif field == ["max", "unavailable"]:
        question = (f"During a rolling update, would {amount} unavailable pods at once "
                    "exceed this budget?")
        expected = not meets_minimum
        caution = "Check how many pods are already unavailable before starting a rollout."
    elif field in (["workers"], ["parallelism"]):
        question = (f"With one task per slot, can {amount} tasks start together "
                    "without waiting for a free slot?")
        caution = "Check worker health, queue depth and resource capacity before promising throughput."
    elif unit == "ms" and "deadline" in field:
        question = f"A job needs {amount} to finish. Is the configured deadline shorter than that?"
        expected = not meets_minimum
        caution = "Include startup delays and retries when estimating how long the job will need."
    elif unit == "ms" and ("window" in field or "timeout" in field):
        question = f"A client needs a wait of {amount}. Is the configured window at least that long?"
        caution = "Check the active settings and the client's own timeouts before relying on this."
    elif unit in ("millicores", "bytes"):
        if unit == "millicores":
            label = "millicore" if suffix == "m" else "core"
            usage = f"{target} CPU {label}{'s' if target != 1 else ''}"
        else:
            resource = "storage" if "storage" in change.path else "memory"
            usage = f"{amount} of {resource}"
        if "requests" in change.path:
            question = f"Does this workload request at least {usage} for scheduling?"
        elif "limits" in change.path:
            question = f"Would a workload using {usage} exceed this limit?"
            expected = not meets_minimum
        else:
            question = f"A workload needs {usage}. Is the configured amount at least that large?"
        caution = "Check actual usage and available capacity before relying on a configured quantity."
    else:
        question = f"A change requires at least {amount} for this field. Does the commit fall short?"
        expected = not meets_minimum
        caution = "Check the deployed configuration before relying on this value."
    return question, expected, caution


def _state(conn, item):
    row = conn.execute(
        "SELECT at, box FROM attempts WHERE item=? ORDER BY id DESC LIMIT 1", (item,)
    ).fetchone()
    if not row:
        return {"attempts": 0, "misses": 0, "box": 0, "due": None}
    attempts, misses = conn.execute(
        "SELECT count(*), count(CASE WHEN recall=0 OR decision=0 THEN 1 END) "
        "FROM attempts WHERE item=?", (item,)
    ).fetchone()
    last, box = row
    return {"attempts": attempts, "misses": misses, "box": box,
            "due": last + 86400 * 2 ** max(0, box - 1)}


def report(path, repo, changes):
    """Report only on the current questions. Never initialize a progress file."""
    # An interruption between the private file creation and SQLite setup can
    # leave a zero-byte file. Reports must not initialize it.
    if not path.exists() or path.stat().st_size == 0:
        return [{"attempts": 0, "misses": 0, "box": 0, "due": None} for _ in changes]
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        return [_state(conn, _item(repo, c)) for c in changes]


def record_recall(path, item, started, recall):
    """Start the wait as soon as the learner submits a value."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600)
    os.close(fd)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""CREATE TABLE IF NOT EXISTS attempts (
            id INTEGER PRIMARY KEY, item TEXT, at INTEGER, recall INTEGER,
            decision INTEGER, delayed INTEGER, box INTEGER)""")
        conn.execute("CREATE INDEX IF NOT EXISTS by_item ON attempts(item, id)")
        prior = _state(conn, item)
        now = int(time.time())
        delayed = prior["due"] is not None and prior["due"] <= started <= now
        # The question itself gives a clue. Commit the recall before showing it.
        # NULL means no decision yet. A correct recall alone cannot advance a box.
        box = prior["box"] if recall else grade({"b": prior["box"]}, False)["b"]
        return conn.execute(
            "INSERT INTO attempts(item,at,recall,delayed,box) VALUES (?,?,?,?,?)",
            (item, now, recall, delayed, box),
        ).lastrowid


def record_decision(path, item, attempt, decision):
    """Complete the same row without holding a write lock while awaiting input."""
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=rw", uri=True)) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            "SELECT id, decision, recall, delayed, box FROM attempts "
            "WHERE item=? ORDER BY id DESC LIMIT 1", (item,)
        ).fetchone()
        # A late answer from another terminal must not overwrite newer progress.
        if not row or row[0] != attempt or row[1] is not None:
            raise ScanError("This attempt is no longer current. Decision not recorded.")
        _, _, recall, delayed, box = row
        if recall and (delayed or not decision):
            box = grade({"b": box}, decision)["b"]
        conn.execute("UPDATE attempts SET at=?, decision=?, box=? WHERE id=?",
                     (int(time.time()), decision, box, attempt))
    return bool(delayed), box


def practice(path, repo, change, start, tip, references):
    question, expected, caution = _challenge(change)
    started = int(time.time())
    print(f"{change.label}\nWhat value is committed at {tip[:12]}? Include units where applicable.")
    print("Press Enter before submitting a value to skip. A submitted value counts even if you "
          "skip the decision. Type ? to record a miss.")
    try:
        while True:
            text = input("Value > ").strip()
            if not text:
                print("Skipped. No attempt recorded.")
                return
            answer = _answer(change.path[-1], text)
            if answer is not None or text == "?":
                break
            print("Unrecognized value. Check the number and units, or press Enter to skip.")
    except (KeyboardInterrupt, EOFError):
        raise ScanError("Practice cancelled. No attempt recorded.") from None

    item = _item(repo, change)
    recall = answer == change.new.quantity
    attempt = record_recall(path, item, started, recall)
    try:
        while True:
            choice = input(question + " [yes/no] > ").strip().lower()
            if not choice:
                print("Skipped decision. Recall saved. The wait has restarted.")
                return
            if choice in {"y", "yes", "n", "no", "?"}:
                break
            print("Please answer yes or no, or press Enter to skip.")
    except (KeyboardInterrupt, EOFError):
        raise ScanError("Decision cancelled. Recall saved. The wait has restarted.") from None

    decision = choice in ({"y", "yes"} if expected else {"n", "no"})
    delayed, box = record_decision(path, item, attempt, decision)
    print(f"{'Delayed check' if delayed else 'Practice'} | box {box} | "
          f"recall {'correct' if recall else 'miss'} | decision {'correct' if decision else 'miss'}")
    print(f"{start[:12]} set {change.old.text}. {tip[:12]} sets {change.new.text}. "
          f"Answer {'yes' if expected else 'no'}.")
    print(caution)
    print(references)
    print("Only a delayed check with both answers correct advances the box.")


def due_label(due):
    if due is None:
        return "unseen"
    if due <= time.time():
        return "due"
    return "due " + datetime.fromtimestamp(due, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
