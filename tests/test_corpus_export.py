"""facts.db → mixed completion/procedure JSONL export.

Honours training_excluded; every record carries non-empty provenance.
Uses tmp_path for the database, never the live facts.db.
"""
import json
import re
import sqlite3

import gaius._core as _core
from gaius._core import cmd_corpus_export, export_facts, write_alpaca_jsonl
from gaius.corpus_export import COMPLETION_FACT_TYPES, RECORD_TYPE_COMPLETION, RECORD_TYPE_PROCEDURE

# Live fact_key is sha256(fact_text)[:32] — a bare hex content hash, not a slug.
_BARE_HEX_HASH = re.compile(r"^[0-9a-fA-F]{32,64}$")

_PROC_TEXT = (
    "Symptom: etcd peer timed out\n"
    "The cluster failed to elect a leader.\n"
    "1. Check etcd member health\n"
    "2. Inspect the peer URLs on each CP\n"
    "3. Restart the degraded member\n"
    "The fix is to restart the degraded member.\n"
)

_HEX_KEY = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


def _db(tmp_path):
    conn = sqlite3.connect(str(tmp_path / "facts.db"))
    conn.execute(
        "CREATE TABLE facts (id INTEGER PRIMARY KEY, fact_key TEXT, domain TEXT, "
        "fact_text TEXT, fact_type TEXT, provenance TEXT, confirmation_count INTEGER, "
        "training_excluded INTEGER DEFAULT 0)"
    )
    return conn


def _insert(conn, *, fact_key, domain, fact_text, fact_type, provenance,
            confirmation_count, training_excluded):
    conn.execute(
        "INSERT INTO facts (fact_key, domain, fact_text, fact_type, provenance, "
        "confirmation_count, training_excluded) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (fact_key, domain, fact_text, fact_type, provenance,
         confirmation_count, training_excluded),
    )


def _user_visible(rec):
    """Concatenate user-visible fields. source is provenance, not user-facing."""
    return " ".join(
        str(rec[k]) for k in ("instruction", "input", "output", "text") if k in rec
    )


def _assert_gate_and_provenance(rec):
    src = rec.get("source")
    assert src, "source key must be present and non-empty"
    assert src["id"] is not None
    assert src["domain"]
    assert src["provenance"]
    assert src["confirmation_count"] is not None
    assert "fact_key" not in rec
    assert rec.get("record_type") in {RECORD_TYPE_COMPLETION, RECORD_TYPE_PROCEDURE}


def test_training_excluded_row_never_emitted(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, fact_key="keep-key", domain="ops", fact_text="keep this fact text",
            fact_type="operational", provenance="auto-mined", confirmation_count=1,
            training_excluded=0)
    _insert(conn, fact_key="drop-key", domain="ops", fact_text="EXCLUDED-SENTINEL",
            fact_type="operational", provenance="auto-mined", confirmation_count=9,
            training_excluded=1)
    conn.commit()

    records = export_facts(conn)
    assert records, "eligible row must be exported"
    ids = {r["source"]["id"] for r in records}
    blobs = [json.dumps(r) for r in records]
    assert "EXCLUDED-SENTINEL" not in "".join(blobs)
    excluded_id = conn.execute(
        "SELECT id FROM facts WHERE fact_key=?", ("drop-key",)
    ).fetchone()[0]
    assert excluded_id not in ids
    keep_id = conn.execute(
        "SELECT id FROM facts WHERE fact_key=?", ("keep-key",)
    ).fetchone()[0]
    assert keep_id in ids
    assert all(r["record_type"] == RECORD_TYPE_COMPLETION for r in records)
    assert all("instruction" not in r for r in records)


def test_provenance_nonempty_on_every_record(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, fact_key="struct-key", domain="net", fact_text="flannel MTU is 1230",
            fact_type="structural", provenance="session", confirmation_count=2,
            training_excluded=0)
    _insert(conn, fact_key="ops-key", domain="ops", fact_text="node has 128GB RAM",
            fact_type="operational", provenance="human", confirmation_count=1,
            training_excluded=0)
    _insert(conn, fact_key="empty-prov", domain="ops", fact_text="missing provenance",
            fact_type="operational", provenance="", confirmation_count=1,
            training_excluded=0)
    conn.commit()

    records = export_facts(conn)
    assert records
    for rec in records:
        _assert_gate_and_provenance(rec)
        assert rec["record_type"] == RECORD_TYPE_COMPLETION
        assert "instruction" not in rec
        assert rec["text"]


def test_null_training_excluded_is_included(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, fact_key="null-gate", domain="ops", fact_text="coalesce treats null as 0",
            fact_type="operational", provenance="auto-mined", confirmation_count=1,
            training_excluded=None)
    conn.commit()
    records = export_facts(conn)
    assert [r["text"] for r in records] == ["coalesce treats null as 0"]
    assert "instruction" not in records[0]
    assert "null-gate" not in _user_visible(records[0])


def test_completion_records_use_fact_text_not_key(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, fact_key="flannel-mtu", domain="net", fact_text="flannel MTU is 1230",
            fact_type="structural", provenance="auto-mined", confirmation_count=1,
            training_excluded=0)
    _insert(conn, fact_key="node-ram", domain="ops", fact_text="node has 128GB RAM",
            fact_type="operational", provenance="auto-mined", confirmation_count=1,
            training_excluded=0)
    conn.commit()
    by_text = {r["text"]: r for r in export_facts(conn)}
    assert by_text["flannel MTU is 1230"]["record_type"] == RECORD_TYPE_COMPLETION
    assert by_text["node has 128GB RAM"]["record_type"] == RECORD_TYPE_COMPLETION
    assert "instruction" not in by_text["flannel MTU is 1230"]
    assert "instruction" not in by_text["node has 128GB RAM"]
    assert "flannel-mtu" not in _user_visible(by_text["flannel MTU is 1230"])
    assert "node-ram" not in _user_visible(by_text["node has 128GB RAM"])


def test_all_completion_fact_types_omit_instruction(tmp_path):
    conn = _db(tmp_path)
    for i, ft in enumerate(sorted(COMPLETION_FACT_TYPES)):
        _insert(conn, fact_key=f"key-{ft}", domain="ops",
                fact_text=f"{ft} statement {i}",
                fact_type=ft, provenance="auto-mined", confirmation_count=1,
                training_excluded=0)
    conn.commit()
    records = export_facts(conn)
    assert len(records) == len(COMPLETION_FACT_TYPES)
    for rec in records:
        assert rec["record_type"] == RECORD_TYPE_COMPLETION
        assert "instruction" not in rec
        assert rec["text"]
        _assert_gate_and_provenance(rec)


def test_procedure_matches_write_procedure_deltas_shape(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, fact_key="etcd-peer-timeout", domain="ops", fact_text=_PROC_TEXT,
            fact_type="procedure", provenance="index", confirmation_count=3,
            training_excluded=0)
    conn.commit()
    records = export_facts(conn)
    assert len(records) == 1
    rec = records[0]
    assert rec["record_type"] == RECORD_TYPE_PROCEDURE
    assert rec["instruction"]
    out = rec["output"]
    assert "**Symptom**:" in out
    assert "**Resolution**:" in out
    assert "1. " in out and "2. " in out and "3. " in out
    assert out.strip().startswith("## ")
    assert rec["instruction"] == "etcd peer timed out"
    assert rec["instruction"] != "etcd-peer-timeout"
    assert "etcd-peer-timeout" not in _user_visible(rec)


def test_min_confirmations_filters(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, fact_key="once", domain="ops", fact_text="seen once",
            fact_type="operational", provenance="auto-mined", confirmation_count=1,
            training_excluded=0)
    _insert(conn, fact_key="twice", domain="ops", fact_text="seen twice",
            fact_type="operational", provenance="auto-mined", confirmation_count=2,
            training_excluded=0)
    conn.commit()
    default = {r["text"] for r in export_facts(conn)}
    assert default == {"seen once", "seen twice"}
    raised = {r["text"] for r in export_facts(conn, min_confirmations=2)}
    assert raised == {"seen twice"}


def test_cmd_writes_jsonl_to_tmp_path(tmp_path, monkeypatch):
    conn = _db(tmp_path)
    _insert(conn, fact_key="keep-key", domain="ops", fact_text="keep this fact text",
            fact_type="operational", provenance="auto-mined", confirmation_count=1,
            training_excluded=0)
    _insert(conn, fact_key="drop-key", domain="ops", fact_text="EXCLUDED-SENTINEL",
            fact_type="operational", provenance="auto-mined", confirmation_count=1,
            training_excluded=1)
    conn.commit()
    conn.close()

    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    out = tmp_path / "train.jsonl"
    cmd_corpus_export(["--out", str(out), "--min-confirmations", "1"])
    lines = [json.loads(line) for line in out.read_text().splitlines() if line.strip()]
    assert lines
    for rec in lines:
        _assert_gate_and_provenance(rec)
        assert "EXCLUDED-SENTINEL" not in json.dumps(rec)
        assert rec.get("instruction") != "drop-key"
        assert rec["record_type"] == RECORD_TYPE_COMPLETION
        assert "instruction" not in rec
    assert write_alpaca_jsonl(lines, tmp_path / "copy.jsonl") == len(lines)


def test_no_emitted_record_has_bare_hex_hash_instruction(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, fact_key=_HEX_KEY, domain="ops", fact_text="node has 128GB RAM",
            fact_type="operational", provenance="auto-mined", confirmation_count=1,
            training_excluded=0)
    _insert(conn, fact_key="bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", domain="ops",
            fact_text=_PROC_TEXT, fact_type="procedure", provenance="index",
            confirmation_count=1, training_excluded=0)
    conn.commit()
    records = export_facts(conn)
    assert records
    for rec in records:
        _assert_gate_and_provenance(rec)
        instr = rec.get("instruction")
        if instr is not None:
            assert not _BARE_HEX_HASH.fullmatch(instr), instr
        assert _HEX_KEY not in _user_visible(rec)
        assert "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb" not in _user_visible(rec)
        assert "fact_key" not in rec


def test_completion_records_carry_no_instruction_key(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, fact_key=_HEX_KEY, domain="ops", fact_text="keep this fact text",
            fact_type="operational", provenance="auto-mined", confirmation_count=1,
            training_excluded=0)
    conn.commit()
    records = export_facts(conn)
    assert records
    for rec in records:
        assert rec["record_type"] == RECORD_TYPE_COMPLETION
        assert "instruction" not in rec
        assert rec["text"] == "keep this fact text"


def test_procedure_records_carry_instruction(tmp_path):
    conn = _db(tmp_path)
    _insert(conn, fact_key=_HEX_KEY, domain="ops", fact_text=_PROC_TEXT,
            fact_type="procedure", provenance="index", confirmation_count=1,
            training_excluded=0)
    conn.commit()
    records = export_facts(conn)
    assert len(records) == 1
    rec = records[0]
    assert rec["record_type"] == RECORD_TYPE_PROCEDURE
    assert "instruction" in rec
    assert rec["instruction"]
    assert not _BARE_HEX_HASH.fullmatch(rec["instruction"])
    assert rec["instruction"] != _HEX_KEY
    assert rec["output"]
