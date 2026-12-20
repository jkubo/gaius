"""Small, deliberate subset of configuration that supports exact comparisons."""

from dataclasses import dataclass
import json
import re

import yaml

from gaius.extract import has_credential

MAX_BYTES = 1024 * 1024
_NAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,95}")
_PRIVATE = re.compile(
    r"secret|vault|credential|token|passw|passwd|private|keyfile|api[-_]?key|auth|"
    r"(^|[/_.-])(env|data|stringData|keys?|certs?|sops|encrypted)([/_.-]|$)", re.I
)
_DURATION = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000, "d": 86_400_000, "w": 604_800_000}
_TIME_FIELDS = {"retention", "timeout", "ttl", "duration", "interval", "period",
                "deadline", "delay", "window", "grace", "expiry", "lifetime"}
_COUNT_FIELDS = {"replicas", "retries", "limit", "concurrency", "workers", "attempts",
                 "threshold", "parallelism", "completions", "history"}
_IMPLICIT = {"milliseconds": "ms", "seconds": "s", "minutes": "m", "hours": "h", "days": "d"}
_MEMORY = {f"{u}i": 1024 ** i for i, u in enumerate("KMGT", 1)}
_MEMORY.update({u: 1000 ** i for i, u in enumerate("kMGT", 1)})
_INTEGER = r"(?:0|[1-9][0-9]{0,8})"
_PART = re.compile(f"({_INTEGER})(ms|[smhdw])")


def safe_name(name):
    return (isinstance(name, str) and _NAME.fullmatch(name)
            and not _PRIVATE.search(name) and not has_credential(name))


def words(name):
    """Split filename separators and camelCase without splitting acronyms."""
    name = re.sub(r"([A-Z])([A-Z][a-z])", r"\1 \2", name)
    return re.findall(r"[a-z]+[0-9]*", re.sub(r"([a-z])([A-Z])", r"\1 \2", name).lower())


@dataclass(frozen=True)
class Value:
    text: str
    unit: str
    amount: int  # normalized to ms, bytes, millicores or a count

    @property
    def quantity(self):
        return self.unit, self.amount


def field_kind(field):
    parts = words(field)
    if not parts:
        return None
    if parts[-1] in ("memory", "storage") or field == "size":
        return "bytes"
    if parts[-1] == "cpu":
        return "millicores"
    if _TIME_FIELDS.intersection(parts) or (len(parts) > 1 and parts[-1] in _IMPLICIT):
        return "ms"
    if parts[-1] in _COUNT_FIELDS or parts[-2:] == ["max", "unavailable"]:
        return "count"
    return None


def quantity(field, raw):
    """Parse bounded, exact quantities. Keep the original spelling for display."""
    if type(raw) not in (int, str):
        return None
    text = str(raw)
    if len(text) > 64:
        return None
    kind = field_kind(field)
    if kind == "bytes":
        match = re.fullmatch(f"({_INTEGER})([KMGT]i|[kMGT])", text)
        if match:
            return Value(text, kind, int(match[1]) * _MEMORY[match[2]])
    elif kind == "millicores":
        match = re.fullmatch(rf"({_INTEGER})(m|\.[0-9]{{1,3}})?", text)
        if match:
            whole, suffix = int(match[1]), match[2] or ""
            amount = whole if suffix == "m" else whole * 1000 + int(suffix[1:].ljust(3, "0"))
            return Value(text, kind, amount)
    elif kind == "ms":
        if re.fullmatch(_INTEGER, text):
            text += next((_IMPLICIT[p] for p in words(field) if p in _IMPLICIT), "")
        start, total, last = 0, 0, _DURATION["w"] + 1
        for part in _PART.finditer(text):
            scale = _DURATION[part[2]]
            if start != part.start() or scale >= last:
                return None
            start, last = part.end(), scale
            total += int(part[1]) * scale
        if start and start == len(text):
            return Value(text, kind, total)
    elif kind == "count" and re.fullmatch(_INTEGER, text):
        return Value(text, kind, int(text))
    return None


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result or key == "<<":
            raise ValueError("duplicate or merged key")
        result[key] = value
    return result


class _Loader(yaml.BaseLoader):
    """Read scalars as strings. Refuse aliases, ambiguous keys and deep trees."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent) or self.peek_event().tag or len(self.states) > 64:
            raise ValueError("unsupported YAML structure")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        return _unique(self.construct_pairs(node, deep))

    def construct_document(self, node):
        # The base loader represents an empty document as a plain, empty
        # scalar. Quoted empty strings are still unsupported documents.
        if isinstance(node, yaml.ScalarNode) and not node.value and node.style is None:
            return None
        return super().construct_document(node)


def _fields(node, path, skipped, destinations):
    if isinstance(node, dict):
        for key, value in node.items():
            if not safe_name(key) or key in {"status", "metadata", "managedFields"}:
                continue
            if isinstance(value, (dict, list)):
                yield from _fields(value, (*path, key), skipped, destinations)
            elif key == "destinationPath" and "backup" in path and isinstance(value, str):
                # Keep only a plain bucket name. No query, credentials or path.
                bucket = re.fullmatch(r"s3://([a-z0-9][a-z0-9.-]{1,61}[a-z0-9])/?", value)
                if bucket and safe_name(bucket[1]):
                    destinations.add(bucket[1])
            elif key == "size" and path[-1:] != ("storage",):
                continue
            elif parsed := quantity(key, value):
                yield (*path, key), parsed
            elif field_kind(key) and re.match(r"[-+]?\d", str(value)):
                skipped.add((*path, key))
    elif isinstance(node, list):
        # Positional array diffs turn container reordering into bogus changes.
        names = [item.get("name") for item in node if isinstance(item, dict)]
        if len(names) == len(node) and all(map(safe_name, names)) and len(set(names)) == len(node):
            for item in node:
                yield from _fields(item, (*path, f"[{item['name']}]"), skipped, destinations)


def _resource(doc):
    if "kind" not in doc:
        return ()
    meta = doc.get("metadata")
    if not isinstance(meta, dict) or not isinstance(doc.get("apiVersion"), str):
        return None
    resource = (doc.get("apiVersion"), doc["kind"], meta.get("namespace", "_"), meta.get("name"))
    return resource if all(map(safe_name, (*resource[0].split("/"), *resource[1:]))) else None


def parse(data, *, is_json=False, unsupported=None, buckets=None):
    """Map stable (resource, path) addresses to typed values. Reject collisions."""
    if len(data) > MAX_BYTES:
        raise ValueError("oversize configuration")
    try:
        text = data.decode("utf-8")
        docs = [json.loads(text, object_pairs_hook=_unique, parse_float=str)] if is_json else yaml.load_all(
            text, Loader=_Loader
        )
        seen, result = set(), {}
        for doc in docs:
            if doc is None:
                continue
            if not isinstance(doc, dict):
                raise ValueError("unsupported document")
            resource = _resource(doc)
            if resource is None:
                continue
            if resource in seen:
                raise ValueError("ambiguous document")
            seen.add(resource)
            skipped, destinations = set(), set()
            for path, value in _fields(doc, (), skipped, destinations):
                result[resource, path] = value
            if unsupported is not None:
                unsupported.update((resource, path) for path in skipped)
            if buckets is not None and len(destinations) == 1:
                buckets[resource] = destinations.pop()
        return result
    except (yaml.YAMLError, TypeError, ValueError, RecursionError, OverflowError) as exc:
        raise ValueError("unsupported configuration") from exc
