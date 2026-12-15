"""Facts carry separate evidence of sightings, endorsements and actual checks.

The provenance arrays record distinct identities but cannot prove independence
(two agents may have seen the same source). Never expose arbitrary array values
or freeform verification output to context. These helpers also accept old DB
rows from read-only clients which have not run the latest migrations.
"""
import json
from datetime import datetime, timezone

from gaius.scoring import DECAY_HALF_LIFE, INFERENCE_HALF_LIFE, staleness_decay


# Review only corrects ranking. A machine review or deferral keeps the pending
# penalty. Human review carries no multiplicative bonus.
REVIEW_STATE_WEIGHT = {
    "auto": 1.0,
    "confirmed": 1.0,
    "pending": 0.6,
    "deferred": 0.6,
    "agent-reviewed": 0.6,
    "rejected": 0.0,
}
NO_DECAY_PROVENANCES = frozenset({"finding", "procedure"})
_FACT_TYPES = ("live", "structural", "procedure", "finding", "operational",
               "security", "observation", "incident")
_UNAVAILABLE = frozenset({"", "unknown", "none", "null", "n/a", "session", "unspecified"})


# Synthetic ingest identities are retained for provenance only. Different
# transports, files or scheduled tasks are not independent agent sessions.
_SYNTHETIC_SESSIONS = frozenset({
    "mcp", "http", "http-adapter", "mcp-session", "http-session", "ansible", "aliases", "reconcile",
})


def session_identity(value):
    """Normalize a potential session ID for comparison and counting."""
    value = value.strip().casefold() if isinstance(value, str) else ""
    return None if value in _UNAVAILABLE or value in _SYNTHETIC_SESSIONS else value


def _get(fact, name):
    try:
        return fact[name]
    except (KeyError, IndexError):
        return None


def _count(fact, field):
    values = _get(fact, field)
    if isinstance(values, str):
        try:
            values = json.loads(values)
        except (ValueError, RecursionError):
            return 0
    if not isinstance(values, list):
        return 0
    if field == "sessions":
        return len({session_identity(v) for v in values} - {None})
    identities = {v.strip().casefold() for v in values if isinstance(v, str)}
    # Avoid counting default identities or ingest jobs as agents or models.
    return len(identities - _UNAVAILABLE - _SYNTHETIC_SESSIONS
               - {"human", "operator", "gaius-ansible", "gaius-aliases"})


def _conflict(fact):
    return bool(_get(fact, "conflict_with")) or _get(fact, "confidence_source") == "contradiction"


def review_weight(fact):
    """Conflicts cannot earn a boost by being deferred or machine reviewed."""
    state = _get(fact, "review_state")
    if state == "rejected" or _get(fact, "outcome") == "rejected" or _get(fact, "tombstoned_at"):
        return 0.0
    if _conflict(fact) or _get(fact, "last_verification_result") in ("fail", "failed"):
        return REVIEW_STATE_WEIGHT["pending"]
    return REVIEW_STATE_WEIGHT.get(state, 1.0)


def cross_agent_support(fact):
    """Use separate sessions as a minimum requirement for a diversity bonus."""
    return (review_weight(fact) == 1.0 and _count(fact, "agents") > 1
            and _count(fact, "sessions") > 1)


def support_counts(fact):
    """Return effective sessions and cross-family support for stored scoring.

    Never give raw repetitions credit beyond the distinct sessions recorded.
    Contradictions and unresolved reviews get only the single-source baseline.
    """
    if review_weight(fact) < 1.0:
        return 1, False
    count = max(1, _count(fact, "sessions"))
    return count, count > 1 and _count(fact, "model_families") > 1


def parse_time(value):
    """Accept ISO timestamps and legacy SQLite UTC timestamps."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        return None


def _human(fact):
    # 'source' defaults to human in legacy DBs. It is never a review signal.
    return (_get(fact, "confidence_source") == "human"
            and _get(fact, "review_state") == "confirmed")


def verification_status(fact, now=None):
    """Classify an actual dated result. An outcome label alone is insufficient."""
    result = _get(fact, "last_verification_result")
    checked = parse_time(_get(fact, "last_verified_at"))
    if not checked or checked > (now or datetime.now(timezone.utc)):
        return "unverified"
    first = parse_time(_get(fact, "first_seen"))
    if first and checked < first:
        return "unverified"
    if result in ("fail", "failed"):
        return "failed"
    if result in ("pass", "passed"):
        return "passed"
    if result == "human-checked" and _human(fact):
        return "human-checked"
    return "unverified"


def _anchor(fact, now):
    """Return effective freshness timestamp and which evidence supplied it."""
    first = parse_time(_get(fact, "first_seen"))
    at, reason = (first, "observed") if first and first <= now else (None, "unknown")
    if _human(fact) and _get(fact, "fact_type") != "live":
        review = parse_time(_get(fact, "human_reviewed_at"))
        if review and review <= now and (at is None or review >= at):
            at, reason = review, "reviewed"
    if verification_status(fact, now) in ("passed", "human-checked"):
        checked = parse_time(_get(fact, "last_verified_at"))
        if at is None or checked >= at:
            at, reason = checked, "checked"
    if first is None and at is None:
        legacy = parse_time(_get(fact, "last_seen"))
        if legacy and legacy <= now:
            at, reason = legacy, "observed"
    return at, reason


def evidence_age_days(fact, now):
    at, _ = _anchor(fact, now)
    return (now - at).total_seconds() / 86400 if at else None


def freshness_factor(fact, now=None):
    """Decay volatile evidence, keeping durable knowledge until superseded.

    Use the existing 90-day observed and 30-day inference half-lives and
    maturity's 3x faster live clock. Unknown age stays readable at half weight.
    An inferred procedure is still an inference.
    """
    kind = _get(fact, "fact_type")
    inferred = _get(fact, "is_inference") in (True, 1, "1")
    if inferred:
        half_life = INFERENCE_HALF_LIFE
    elif kind == "live":
        half_life = DECAY_HALF_LIFE / 3.0
    elif kind in ("structural", "finding", "procedure") or _get(fact, "provenance") in NO_DECAY_PROVENANCES:
        return 1.0
    else:
        half_life = DECAY_HALF_LIFE
    age = evidence_age_days(fact, now or datetime.now(timezone.utc))
    return staleness_decay(age if age is not None else half_life, half_life)


def evidence_summary(fact, now=None):
    """Return only bounded, structured evidence suitable for a result header."""
    now = now or datetime.now(timezone.utc)
    at, basis = _anchor(fact, now)
    state = _get(fact, "review_state")
    kind = _get(fact, "fact_type")
    verification = verification_status(fact, now)
    checked = parse_time(_get(fact, "last_verified_at")) if verification != "unverified" else None
    return {
        "fact_type": kind if kind in _FACT_TYPES else "unknown",
        "inferred": _get(fact, "is_inference") in (True, 1, "1"),
        "sessions": _count(fact, "sessions"),
        "agents": _count(fact, "agents"),
        "model_families": _count(fact, "model_families"),
        "review": state if state in REVIEW_STATE_WEIGHT else "unknown",
        "human_reviewed": _human(fact),
        "verification": verification,
        "verification_age_days": (now - checked).days if checked else None,
        "conflict": _conflict(fact),
        "freshness_basis": basis,
        "age_days": (now - at).days if at else None,
    }


def evidence_label(fact, now=None):
    e = evidence_summary(fact, now)
    review = "human" if e["human_reviewed"] else e["review"]
    conflict = " conflict" if e["conflict"] else ""
    age = f'{e["freshness_basis"]}={e["age_days"]}d' if e["age_days"] is not None else "age=?"
    kind = e["fact_type"]
    inferred = " inferred" if e["inferred"] else ""
    verification = e["verification"]
    if e["verification_age_days"] is not None and e["freshness_basis"] != "checked":
        verification += f'({e["verification_age_days"]}d)'
    return (f'{kind}{inferred} review={review}{conflict} {verification} {age} '
            f'sessions={e["sessions"]} agents={e["agents"]} families={e["model_families"]}')
