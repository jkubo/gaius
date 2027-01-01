"""Task-specific admission for mined notes. No changes to manual search or storage."""
import re

from gaius.evidence import evidence_age_days, parse_time
from gaius.prompt_scope import MAX_NOTES, Scope, fields, revision, strip_labels
from gaius.scoring import INFERENCE_HALF_LIFE


LIMITS = dict.fromkeys(("classic", "codex", "claude", "opencode", "agy"), MAX_NOTES)
SECOND_SLOT = {"codex": 0.50, "claude": 0.85, "opencode": 0.85, "agy": 0.85}
FILTERS = ("inactive", "stale", "site_absent", "scope_mismatch", "missing_scope", "control_mismatch",
           "older_revision", "ambiguous", "incomplete", "unrelated", "weak_match", "weak_tail")
_WORDS = re.compile(r"\w+(?:[.-]\w+)*")
_GENERIC = frozenset("""
    the and for from that this these those with into about can could should would
    what when where which who why how are was were have has had not you your our its
    did does doing will may might being been between during is it to on of
    all any more than some just please new also use make get set need want try
    run check look see now current per through after before only then here there
    status state site lane region tenant namespace cluster project environment
    control controls under requested effective fallback applicable policy ticket
""".split())
_INACTIVE = re.compile(
    r"\b(?:status|state)(?:\s*[:=]\s*(?:archived|expired|superseded|revoked)\b"
    r"|\s+(?:archived|expired|superseded|revoked)(?=$|[.,;]|\s+(?:revision|version)\b))")
_EXPIRES = re.compile(
    r"\b(?:expires(?:_at)?|valid_until)\s*[:=]\s*"
    r"(\d{4}-\d\d-\d\d(?:[t ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:z|[+-]\d\d:?\d\d)?)?)"
    r"(?![\w:+-])")


def resolve(requested, env, *, prompt):
    """Only recognized prompt hooks honor an opt-in. Never infer from task text."""
    if requested:
        return requested
    if prompt and env.get("GAIUS_HOOK_ACTIVE") == "1":
        harness = env.get("GAIUS_HOOK_HARNESS")
        if harness not in SECOND_SLOT:
            return "classic"
        name = env.get(f"GAIUS_{harness.upper()}_CONTEXT_POLICY", env.get("GAIUS_CONTEXT_POLICY"))
        if name == "adaptive":
            return harness
        if name in LIMITS:
            return name
    return "classic"


def trace_policy(report):
    """Validate bounded policy metadata and accept legacy traces without it."""
    name = report.get("context_policy", "classic")
    if not isinstance(name, str) or name not in LIMITS:
        raise ValueError("unknown context policy")
    controls = report.get("control_count", 0)
    if type(controls) is not int or not 0 <= controls <= MAX_NOTES or (controls and name == "classic"):
        raise ValueError("invalid control count")
    maximum = MAX_NOTES if name == "classic" else (controls or 2)
    limit = report.get("limit", maximum)
    if type(limit) is not int or not len(report["selected"]) <= limit <= maximum:
        raise ValueError("invalid context limit")
    return name, limit


def depth(name, task):
    if name == "classic":
        return MAX_NOTES, 0
    scope = Scope(task.casefold())
    return scope.limit, min(MAX_NOTES, len(scope.controls))


class PromptPolicy:
    """Admit high-confidence evidence, with one slot per named control.

    These are conservative heuristics, not probabilities of truth. Evidence
    policy, credential screening and the semantic floor remain independent.
    """
    def __init__(self, name, task):
        self.name = name
        query = task.casefold()
        self.scope = Scope(query)
        self.scopes = self.scope.fields
        self.used = set()

        terms = strip_labels(query, self.scopes) if self.scopes else query
        self.terms = {w for w in _WORDS.findall(terms)[:128]
                      if len(w) >= 3 and not w.isdecimal() and w not in _GENERIC}
        self.leader = None

    def assess(self, fact, cosine, now):
        """Return a fixed exclusion reason or the match strength. Never log text."""
        text = fact["fact_text"].casefold()
        if _INACTIVE.search(text) or re.search(
                r"\b(?:rev(?:ision)?[ =:]+\d+)\s*[,|]\s*(?:archived|expired|revoked|superseded)\b", text):
            return "inactive"
        for stamp in _EXPIRES.findall(text):
            expires = parse_time(stamp.upper())
            if expires and expires <= now:
                return "inactive"
        if fact["fact_type"] == "live" or fact["is_inference"]:
            age = evidence_age_days(fact, now)
            if age is None or age >= 2 * INFERENCE_HALF_LIFE:
                return "stale"
        reason, complete = self.scope.check(text)
        if reason:
            return reason
        if self.scope.controls:
            if not self.scope.control(text):
                return "control_mismatch"
            if complete and self.scope.required:
                return "strong"
        hits = len(self.terms.intersection(_WORDS.findall(text)))
        if (hits >= 2 or (hits and (len(self.terms) == 1 or complete))
                or (complete and not self.terms)
                or (cosine is not None and cosine >= 0.65)):
            return "strong"
        if not hits:
            return "unrelated"
        return "partial" if self.name == "codex" else "weak_match"

    def shortlist(self, ranked, counts):
        """Select a unique revision for each requested control before truncation.

        Compare revisions only inside a single scoped control. Reject ambiguous
        winners and incomplete groups instead of presenting a misleading subset.
        """
        if not self.scope.controls:
            return ranked
        groups = {k: {} for k in self.scope.controls}
        for row in ranked:
            text = row["entry"]["fact"]["fact_text"].casefold()
            groups[self.scope.control(text)].setdefault(text, row)
        winners = []
        for candidates in groups.values():
            if len(candidates) == 1:
                winners.extend(candidates.values())
            elif candidates:
                versions = [(revision(t), r) for t, r in candidates.items()]
                # Never compare revision numbers across unrelated scopes.
                # Requested fields already matched, including unlabelled prose.
                identities = [{k: v for k, v in fields(t).items() if k not in self.scopes}
                              for t in candidates]
                if (self.scope.required and all(v is not None for v, _ in versions)
                        and all(len(s) == 1 for k, s in self.scopes.items() if k != "workload")
                        and all(d == identities[0] for d in identities)):
                    latest = max(v for v, _ in versions)
                    best = [r for v, r in versions if v == latest]
                    if len(best) == 1:
                        winners.extend(best)
                        counts["older_revision"] += len(versions) - 1
                        continue
                counts["ambiguous"] += len(candidates)
        if len(winners) != len(groups):
            counts["incomplete"] += 1
            return []
        # A request without a site must never combine controls from two sites.
        union = {}
        for winner in winners:
            for k, values in fields(winner["entry"]["fact"]["fact_text"].casefold()).items():
                if k not in self.scopes:
                    union.setdefault(k, set()).update(values)
        if any(len(values) > 1 for values in union.values()):
            counts["ambiguous"] += len(winners)
            return []
        return sorted(winners, key=lambda r: r["priority"], reverse=True)

    def admits_slot(self, strength, priority, text=""):
        """Call in rank order after budget and display checks, before session dedup."""
        if strength != "strong":
            return False
        if self.scope.controls:
            control = self.scope.control(text.casefold())
            if not control or control in self.used:
                return False
            self.used.add(control)
            return True
        if self.leader is None:
            self.leader = strength, priority
            return True
        first, best = self.leader
        return first == strength == "strong" and best * SECOND_SLOT[self.name] <= priority <= best
