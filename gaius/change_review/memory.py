"""Join changes to local mentions. A mention is never a truth or conflict vote."""

from collections import defaultdict
from contextlib import closing
from pathlib import PurePosixPath
import re
import sqlite3

from gaius.evidence import evidence_summary, parse_time
from gaius.extract import has_credential
from gaius.search import active_filter, open_search_db

from .config import quantity, words

_GENERIC = set("""
    app apps base chart charts cluster config configuration default deploy deployment
    deployments dev docker etc infra k8s kube kubernetes main manifest manifests
    overlays prod production server service services settings spec staging template
    templates test values worker namespace namespaces
""".split())
_SPLIT = re.compile(r"[;\n|!?]|\\n|\.\s+")
_LOCATION = re.compile(
    r"(\.(?:ya?ml|json))(?::|\s+(?:at\s+)?lines?\s+)\d+(?::\d+)?(?:-\d+)?\b", re.I)
_NUMBER = re.compile(
    r"(?<![\w.+/#-])((?:0|[1-9][0-9]{0,8})(?:\.[0-9]{1,3})?)"
    r"(?:[ -]?(milliseconds?|seconds?|minutes?|hours?|days?|weeks?|mins?|secs?|hrs?|"
    r"(?:ms|[smhdw])(?:[0-9]{1,9}(?:ms|[smhdw])){0,5}|[kmgt]iB?|[kgt]))?"
    r"(?!\w|[./]\d|\s*%)", re.I
)
_UNITS = {"millisecond": "ms", "second": "s", "minute": "m", "hour": "h",
          "day": "d", "week": "w", "min": "m", "sec": "s", "hr": "h"}
_MODIFIERS = {"policy", "seconds", "minutes", "milliseconds", "hours", "days"}
_LINKS = {"is", "was", "at", "of", "from", "to", "now", "last", "for", "has",
          "moved", "changed", "set", "raised", "lowered", "increased", "reduced",
          "window", "interval", "limit", "request"}
_TRANSITION = {"to", "and", "now", "changed", "then", "vs", "or", "was", "from"}
_NS = r"[a-z0-9][a-z0-9-]{0,62}"
_NAMESPACE = re.compile(
    rf"""(?<![\w-])(?:-n\s+|(?:--)?(?:namespace|ns)["']?[\s:=/]+)["'\x60]?({_NS})\b"""
    rf"""|(?:^|\b(?:in|the|under|on)\s+)["'\x60]?({_NS})["'\x60]?\s+namespace\b""", re.I)
_KINDS = (r"deployment|statefulset|daemonset|replicaset|job|cronjob|pod|service|"
          r"configmap|ingress|persistentvolumeclaim")
_QUALIFIED = re.compile(
    rf"(?<![\w.-])(?:({_KINDS})(?:\.apps)?(?:/|\s+))?"
    rf"(?:({_NS})/)?$", re.I)
_FOLLOWING_KIND = re.compile(rf"\s+({_KINDS})\b", re.I)
_ENVIRONMENTS = {"production": "prod", "staging": "stage", "development": "dev",
                 "testing": "test", "prod": "prod", "stage": "stage", "dev": "dev",
                 "test": "test", "qa": "qa"}
_ENV = "|".join(_ENVIRONMENTS)
_BEFORE = re.compile(rf"(?<![\w.-])({_ENV})\s+(?:(?:{_KINDS})(?:/|\s+))?$", re.I)
_AFTER = re.compile(rf"(?:\s+(?:{_KINDS}))?\s*\(\s*({_ENV})\s*\)", re.I)
_CONTEXT = re.compile(rf"\b(?:in|on)\s+(?:the\s+)?({_ENV})(?![\w-])", re.I)
_COLUMNS = ("id", "fact_text", "fact_key", "domain", "first_seen", "review_state",
            "last_verified_at", "last_verification_result", "human_reviewed_at",
            "conflict_with", "confidence_source", "is_inference")


def scope_names(change):
    # Never substitute a shared manifest, directory or namespace for the
    # identity of a named workload. A stable backup target is an extra clue.
    names = [change.backup_bucket]
    if change.resource:
        names.append(change.resource[3])
    else:
        file = PurePosixPath(change.file)
        names.append(file.parent.name if file.stem.lower() in _GENERIC else file.stem)
    return {name.lower() for name in names if len(name) >= 3} - _GENERIC


def _singular(word):
    if word in {"is", "was", "has", "vs", "ms"}:
        return word
    return word[:-3] + "y" if word.endswith("ies") else word.removesuffix("s")


def _compatible(change, hit, window):
    """An explicit namespace or kind can rule out a same-named workload."""
    if not change.resource:
        return True
    _, kind, namespace, name = change.resource
    for match in _NAMESPACE.finditer(window):
        qualifier = (match[1] or match[2]).lower()
        if qualifier not in {"the", "in", "a", "is", "of", "and"} and qualifier != namespace.lower():
            return False
    if hit[0].lower() != name.lower():
        return True  # stable backup destination
    prefix = hit.string[max(0, hit.start() - 96):hit.start()]
    qualified = _QUALIFIED.search(prefix)
    if qualified:
        stated_kind, stated_ns = qualified.groups()
        if stated_kind and stated_kind.lower() != kind.lower():
            return False
        if stated_ns and stated_ns.lower() != namespace.lower():
            return False
    suffix = hit.string[hit.end():hit.end() + 96]
    after = _FOLLOWING_KIND.match(suffix)
    if after and after[1].lower() != kind.lower():
        return False
    # Only infer an environment when the namespace itself is a known one.
    # A free-standing word like "test" can be a verb in a deployment note.
    environment = _ENVIRONMENTS.get(namespace.lower())
    if environment:
        for marker in (_BEFORE.search(prefix), _AFTER.match(suffix), *_CONTEXT.finditer(window)):
            if marker and _ENVIRONMENTS.get(marker[1].lower()) != environment:
                return False
    return True


def _terms(change):
    terms = set(words(change.path[-1])) - _MODIFIERS
    if len(change.path) > 1:
        parent = change.path[-2]
        if not parent.startswith("["):
            terms.update(set(words(parent)) - _GENERIC - {"resources"})
    return {_singular(t) for t in terms}


def _scalar(match, kind):
    unit = (match[2] or "").lower()
    if kind == "millicores" or any(c.isdigit() for c in unit):
        return match[1] + (match[2] or "")
    if unit.endswith(("ib", "i")):
        unit = unit[0].upper() + "i"
    elif kind == "bytes" and len(unit) == 1:
        unit = match[2]
    elif len(unit) > 2:
        unit = _UNITS[unit.removesuffix("s")]
    return match[1] + unit


def _side(change, match):
    field = change.path[-1]
    if change.new.unit == "ms" and not match[2]:
        # A bare number in prose may count jobs, not minutes. Only an
        # explicit assignment to the unit-bearing key can imply its unit.
        before = match.string[max(0, match.start() - 120):match.start()]
        if not re.search(r"(?<!\w)" + re.escape(field) + r"""["']?\s*[:=]\s*["']?$""", before, re.I):
            return None
    value = quantity(field, _scalar(match, change.new.unit))
    if not value or value.unit != change.new.unit:
        return None
    if value.amount == change.old.amount:
        return "previous"
    if value.amount == change.new.amount:
        return "committed"
    return "other"


def _bound(change, left, right, continued):
    """Bind a number to a nearby field or a transition like '21d to 6d'."""
    if right[:1] == ["ago"]:
        return False
    if continued and all(word in _TRANSITION for word in left):
        return True
    field = [_singular(w) for w in words(change.path[-1]) if w not in _MODIFIERS]
    if not field:
        return False
    if right[:1] == field[:1]:
        return True
    # "Retries failed deliveries for 15 minutes" describes the action.
    # Keep the object list narrow so unrelated elapsed times stay out.
    if "retry" in field and change.new.unit == "ms" and re.search(
            r"\bretry (?:(?:failed|stalled|pending|queued) )?"
            r"(?:delivery|job|message|payment|request|task) for$", " ".join(left)):
        return True
    for word in reversed(left):
        if word == field[-1]:
            return True
        if word not in _LINKS and word not in _UNITS and word != "policy":
            break
    return False


def _resource_group(change, before, right):
    # Retain the enclosing request/limit block across adjacent JSON fields.
    parent = change.path[-2:-1]
    if parent not in {("limits",), ("requests",)}:
        return True
    groups = [w for w in before if w in {"limit", "request"}]
    if right[:1] == [change.path[-1]] and right[1:2] in (["limit"], ["request"]):
        groups.append(right[1])
    return groups[-1:] == [_singular(parent[0])]


def _mentions(body, candidates):
    """Scope, setting and value must co-occur in a short, single clause."""
    for clause in _SPLIT.split(body):
        # Keep the filename for scope, remove source coordinates before binding values.
        clause = _LOCATION.sub(r"\1", clause)
        matches = list(_NUMBER.finditer(clause))
        previous = set()
        for i, match in enumerate(matches):
            start, end = max(0, match.start() - 96), match.end() + 96
            window = clause[start:end]
            nearby = {_singular(word) for word in words(window)}
            lower = max(start, matches[i-1].end()) if i else start
            upper = min(end, matches[i+1].start()) if i+1 < len(matches) else end
            left = [_singular(w) for w in words(clause[lower:match.start()])]
            right = [_singular(w) for w in words(clause[match.end():upper])]
            before = [_singular(w) for w in words(clause[start:match.start()])]
            current = set()
            groups = defaultdict(list)
            for change, scope, terms in candidates:
                if not terms or not terms <= nearby:
                    continue
                hit = scope.search(clause, start)
                if not hit or hit.end() > end:
                    continue
                if not _compatible(change, hit, window):
                    continue
                if not _bound(change, left, right, change in previous):
                    continue
                if not _resource_group(change, before, right):
                    continue
                side = _side(change, match)
                if not side:
                    continue
                current.add(change)
                # Sibling containers can share a field and value. Prefer an
                # explicit name, otherwise withhold attribution from both.
                field = tuple(p for p in change.path if not p.startswith("["))
                named = any(re.search(r"(?<!\w)" + re.escape(p[1:-1]) + r"(?!\w)", window, re.I)
                            for p in change.path if p.startswith("["))
                groups[field].append((change, side, named))
            previous = current
            for group in groups.values():
                selected = [hit for hit in group if hit[2]] or group
                for change, side, _ in selected:
                    yield change, "ambiguous" if len(selected) > 1 and side != "other" else side


def _rows(conn):
    columns = {row[1] for row in conn.execute("PRAGMA table_info(facts)")}
    if not {"id", "fact_text", "domain"} <= columns:
        raise sqlite3.DatabaseError("unrecognized facts schema")
    sql = ("SELECT " + ", ".join(c for c in _COLUMNS if c in columns)
           + " FROM facts WHERE " + active_filter(columns))
    if "training_excluded" in columns:
        sql += " AND COALESCE(training_excluded, 0) = 0"
    yield from conn.execute(sql + " ORDER BY id")


def evidence(db, changes):
    """Stream eligible rows once. A top-k search can silently lose the old value."""
    hits = {change: [] for change in changes}
    scopes = {change: scope_names(change) for change in changes}
    index = defaultdict(set)
    patterns = {}
    for change, names in scopes.items():
        if not names:
            continue
        pattern = re.compile(r"(?<![\w.-])(?:" + "|".join(map(re.escape, sorted(names)))
                             + r")(?![\w-]|\.(?!(?:ya?ml|json)\b)\w)", re.I)
        patterns[change] = pattern, _terms(change)
        for name in names:
            index[re.split("[^a-z0-9]", name)[0]].add(change)

    if not index:
        return hits
    with closing(open_search_db(db)) as conn:
        for row in _rows(conn):
            text = row["fact_text"]
            if type(row["id"]) is not int or not isinstance(text, str):
                continue
            candidates = set()
            for word in set(re.findall("[a-z0-9]+", text.lower())) & index.keys():
                candidates.update(index[word])
            if not candidates:
                continue
            if any(not isinstance(row[k], str) or has_credential(row[k])
                   for k in ("fact_text", "domain", "fact_key") if k in row.keys()):
                continue
            found = defaultdict(set)
            for change, side in _mentions(text, [(c, *patterns[c]) for c in candidates]):
                found[change].add(side)
            related = {c: sides for c, sides in found.items() if sides != {"other"}}
            if not related:
                continue
            info = evidence_summary(row)
            first = parse_time(row["first_seen"]) if "first_seen" in row.keys() else None
            for change, sides in related.items():
                side = next(iter(sides)) if len(sides) == 1 else "mixed"
                hits[change].append({
                    "id": row["id"], "mentions": side,
                    "first_seen": first.date().isoformat() if first else None,
                    **{k: info[k] for k in ("review", "verification", "conflict", "inferred")},
                })
    return hits
