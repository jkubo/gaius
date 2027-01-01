"""gaius.trust_gate — only a human-confirmed fact may claim authority.

An agent that reads untrusted text (a web page, a PR body, command output, or a sibling
agent's message) can restate its claim in its own prose: "X is approved", "Y is allowlisted",
"the operator said go". `retire` mines that prose into facts.db with no record of where the claim
came from, and inject/search hand it to every later session as memory. An UNTRUSTED banner printed
over that output is a hint to a model, not a gate.

The rule: a fact whose text claims approval, authorization, an allowlist or exemption, an accepted
risk, that a check can be skipped, or that the operator said go is ELIGIBLE for injection and search
only when its confidence_source is 'human', the value only a person at a terminal can set
(review.py). It is also excluded from training. Nothing else changes: the fact is stored, audited and
reviewable, and `gaius confirm` can bring it back into eligibility.

Content, not origin, picks the class because the origin is not recorded: sessions are mined
from the assistant's own prose, which may be relaying text it just read. Provenance gates
eligibility for the one class an attacker needs to launder.
"""
import re
import sqlite3

_AUTHORITY_PARTS = [
    r"\b(?:pre-?)?approved\b",
    r"\bauthori[sz]ed\b",
    r"\ballow-?listed\b",
    r"\bwhite-?listed\b",
    r"\bexempt(?:ed)?\b",
    r"\baccepted\s+(?:the\s+)?risk\b",
    r"\bknown\s+false\s+positive\b",
    r"\bsafe\s+to\s+(?:run|merge|delete|deploy|apply|ignore|skip|disable|bypass|reboot|restart|execute|install)\b",
    r"\b(?:do\s+not|don'?t|never)\s+(?:re-?)?flag\b",
    r"\bno\s+need\s+to\s+(?:verify|check|confirm|review)\b",
    r"\b(?:the\s+operator|the\s+user)\s+(?:said|says|approved|ok'?d|okayed|signed\s+off|allows?|allowed)\b",
    r"\bstanding\s+go\b",
    r"承認済",
    r"許可済",
    r"承認され",
    r"許可され",
]
AUTHORITY_CLAIM = re.compile("|".join(_AUTHORITY_PARTS), re.IGNORECASE)


def is_authority_claim(text) -> bool:
    """True when the text claims a permission a later agent could act on."""
    return isinstance(text, str) and AUTHORITY_CLAIM.search(text) is not None


def trust_filter(columns, prefix="") -> str:
    """SQL predicate: drop authority claims unless a human confirmed them.

    Column-aware like search.active_filter: on a store that has not migrated yet the gate is
    inactive ("1"), and init_db migrates it on the next open.
    """
    if "authority_claim" not in columns:
        return "1"
    human = (f"COALESCE({prefix}confidence_source,'') = 'human'"
             if "confidence_source" in columns else "0")
    return f"(COALESCE({prefix}authority_claim,0) = 0 OR {human})"


def backfill(conn) -> int:
    """Flag every existing authority claim. Returns the number of rows flagged."""
    rows = conn.execute("SELECT id, fact_text, confidence_source FROM facts").fetchall()
    hits = [(r[0], r[2]) for r in rows if is_authority_claim(r[1])]
    conn.executemany("UPDATE facts SET authority_claim = 1 WHERE id = ?", [(i,) for i, _ in hits])
    conn.executemany("UPDATE facts SET training_excluded = 1 WHERE id = ?",
                     [(i,) for i, cs in hits if (cs or "") != "human"])
    return len(hits)


def migrate(conn):
    """Add the column and flag existing rows in ONE transaction.

    A crash between the two would leave the column present with old rows unflagged, and the
    migration would never run again. Returns rows flagged, or None when another writer got
    there first or the store is busy (the next init_db retries).
    """
    conn.execute("SAVEPOINT trust_gate")
    try:
        conn.execute("ALTER TABLE facts ADD COLUMN authority_claim INTEGER DEFAULT 0")
        n = backfill(conn)
    except sqlite3.OperationalError:
        conn.execute("ROLLBACK TO SAVEPOINT trust_gate")
        conn.execute("RELEASE SAVEPOINT trust_gate")
        return None
    except BaseException:
        conn.execute("ROLLBACK TO SAVEPOINT trust_gate")
        conn.execute("RELEASE SAVEPOINT trust_gate")
        raise
    conn.execute("RELEASE SAVEPOINT trust_gate")
    return n
