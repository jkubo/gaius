"""gaius.corpus_export — facts.db rows to mixed completion/procedure JSONL.

Honours the existing training_excluded gate (COALESCE(training_excluded,0)=0).
Does not recompute or bypass it. Every emitted record carries a non-empty
``source`` object with fact id, domain, provenance, and confirmation_count.

Two shapes, discriminated by ``record_type``, in one JSONL:

- ``completion`` — fact statement as ``text`` plus ``source``. No instruction
  field, no invented question, no templated prompt. Used for fact_type in
  structural, operational, security, finding, observation, live (and any
  other non-procedure type: a fact is a statement).
- ``procedure`` — genuine instruction/output pair from extract_procedure
  trigger / steps / resolution.

``fact_key`` is a content hash, not a slug. It is never copied into any
user-visible field. This module never calls an LLM.

Facade convention (see ARCHITECTURE.md): shared hub is imported from
gaius._core at the top; _core re-imports this module's public symbols
beside the corpus_audit re-export, before the COMMANDS dict.
"""
import argparse
import json
import re
import sqlite3
import sys
from pathlib import Path

import gaius._core as _core
from gaius.extract import extract_procedure

# Explicit column list — never SELECT *. Order is load-bearing for _row_fields.
# fact_key is selected so the row layout stays stable; it is never emitted.
EXPORT_COLUMNS = (
    "id",
    "domain",
    "fact_key",
    "fact_text",
    "fact_type",
    "provenance",
    "confirmation_count",
)

_EXPORT_SELECT = (
    "SELECT " + ", ".join(EXPORT_COLUMNS) + " "
    "FROM facts "
    "WHERE COALESCE(training_excluded, 0) = 0 "
    "AND COALESCE(confirmation_count, 0) >= ?"
)

_NUMBERED_STEP = re.compile(r"^\s*\d+\.\s+(.+?)$", re.MULTILINE)

# Trigger patterns mirrored from extract_procedure — used only when that
# helper returns None, so the fallback still never consults fact_key.
_TRIGGER_PATTERNS = (
    r"(?:symptom|error|issue|problem|failure)[:;]\s*(.+?)$",
    r"(?:when|after)\s+(.+?)(?:,|$)",
)

RECORD_TYPE_COMPLETION = "completion"
RECORD_TYPE_PROCEDURE = "procedure"

COMPLETION_FACT_TYPES = frozenset({
    "structural",
    "operational",
    "security",
    "finding",
    "observation",
    "live",
})


def _row_fields(row):
    """Unpack an explicit-column SELECT row (tuple or sqlite3.Row)."""
    return (
        row[0],  # id
        row[1],  # domain
        row[2],  # fact_key (never emitted)
        row[3],  # fact_text
        row[4],  # fact_type
        row[5],  # provenance
        row[6],  # confirmation_count
    )


def _source(fact_id, domain, provenance, confirmation_count):
    """Build the non-empty source object, or None if any required field is empty."""
    if fact_id is None or confirmation_count is None:
        return None
    domain = (domain or "").strip()
    provenance = (provenance or "").strip()
    if not domain or not provenance:
        return None
    return {
        "id": fact_id,
        "domain": domain,
        "provenance": provenance,
        "confirmation_count": confirmation_count,
    }


def _render_procedure_body(proc):
    """Match write_procedure_deltas markdown (trigger / steps / resolution).

    The session footer in write_procedure_deltas is omitted: fact rows have no
    session_id, and provenance lives on the JSON ``source`` object instead.
    """
    parts = [
        f"\n## {proc['trigger']}\n\n",
        f"**Symptom**: {proc['trigger']}\n\n",
    ]
    for i, step in enumerate(proc["steps"], 1):
        parts.append(f"{i}. {step}\n")
    parts.append(f"\n**Resolution**: {proc.get('resolution', 'See final step above')}\n")
    if not proc.get("complete"):
        parts.append("**Status**: Incomplete — no clear resolution identified\n")
    return "".join(parts)


def _trigger_from_text(fact_text):
    """Symptom/error line from the fact body. Never fact_key."""
    text = fact_text or ""
    for pat in _TRIGGER_PATTERNS:
        m = re.search(pat, text[:500], re.IGNORECASE | re.MULTILINE)
        if m:
            trigger = m.group(1).strip()
            if trigger:
                return trigger
    return None


def _procedure_from_text(fact_text):
    """Reuse extract_procedure; fall back to numbered steps / body.

    The fallback trigger comes from the fact text (same patterns as
    extract_procedure), never from fact_key.
    """
    proc = extract_procedure(fact_text)
    if proc is not None:
        return proc
    text = fact_text or ""
    steps = [s.strip() for s in _NUMBERED_STEP.findall(text) if s.strip()]
    if not steps:
        body = text.strip()
        if not body:
            return None
        steps = [body]
    return {
        "trigger": _trigger_from_text(text) or "Unknown trigger",
        "steps": steps,
        "resolution": steps[-1],
        "complete": True,
    }


def _completion_record(fact_text, source):
    """COMPLETION-style record: the fact statement plus provenance. No instruction."""
    text = (fact_text or "").strip()
    if not text:
        return None
    return {
        "record_type": RECORD_TYPE_COMPLETION,
        "text": text,
        "source": source,
    }


def _procedure_record(fact_text, source):
    """Instruction/output pair from extract_procedure trigger / steps / resolution."""
    proc = _procedure_from_text(fact_text)
    if proc is None:
        return None
    instruction = (proc.get("trigger") or "").strip()
    output = _render_procedure_body(proc).strip()
    if not instruction or not output:
        return None
    return {
        "record_type": RECORD_TYPE_PROCEDURE,
        "instruction": instruction,
        "input": "",
        "output": output,
        "source": source,
    }


def _export_record(row):
    """Turn one SELECT row into a completion or procedure dict, or None."""
    fact_id, domain, _fact_key, fact_text, fact_type, provenance, confirmation_count = _row_fields(row)
    source = _source(fact_id, domain, provenance, confirmation_count)
    if source is None:
        return None
    ft = (fact_type or "operational").strip().lower() or "operational"
    if ft == RECORD_TYPE_PROCEDURE:
        return _procedure_record(fact_text, source)
    # COMPLETION_FACT_TYPES plus any other non-procedure type: a fact is a
    # statement. Forcing a question onto it is the defect this export stops.
    return _completion_record(fact_text, source)


def export_facts(conn: sqlite3.Connection, min_confirmations: int = 1) -> list:
    """Export training-eligible facts as completion/procedure records.

    Filter is the existing gate: COALESCE(training_excluded, 0) = 0. This
    function does not call enforce_training_excluded and does not recompute
    supersession signals.
    """
    rows = conn.execute(_EXPORT_SELECT, (min_confirmations,)).fetchall()
    records = []
    for row in rows:
        rec = _export_record(row)
        if rec is not None:
            records.append(rec)
    return records


def write_alpaca_jsonl(records, path) -> int:
    """Write records as JSONL. Returns the number of lines written."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w") as f:
        for rec in records:
            f.write(json.dumps(rec) + "\n")
    return len(records)


def cmd_corpus_export(args):
    """Export facts.db rows to mixed completion/procedure JSONL.

    Usage: gaius corpus-export --out FILE [--min-confirmations N]
    """
    p = argparse.ArgumentParser(prog="gaius corpus-export")
    p.add_argument("--out", "-o", required=True, help="JSONL output path")
    p.add_argument("--min-confirmations", type=int, default=1,
                   help="Minimum confirmation_count (default: 1)")
    ns = p.parse_args(args)
    if ns.min_confirmations < 0:
        print("corpus-export: --min-confirmations must be >= 0", file=sys.stderr)
        return 1
    conn = sqlite3.connect(f"file:{_core.DB_PATH}?mode=ro", uri=True)
    try:
        records = export_facts(conn, min_confirmations=ns.min_confirmations)
    finally:
        conn.close()
    n = write_alpaca_jsonl(records, ns.out)
    print(f"corpus-export: wrote {n} records to {ns.out}")
