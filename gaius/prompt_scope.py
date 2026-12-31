"""Bounded, local scope hints for automatic context. Never persist query values."""
import re


MAX_NOTES = 8
_NAME = r"[\w-]+(?:\.[\w-]+)*"
_LABEL = re.compile(
    rf"\b(site|lane|region|tenant|namespace|cluster|project|environment|env|service|workload)"
    rf"""\s*[:=]\s*(?:"([^"\n]{{1,120}})"|'([^'\n]{{1,120}})'|({_NAME}))""")
_PAIR = re.compile(rf"\b(site|lane)\s+({_NAME})")
_PLACE = re.compile(rf"\b(?:at|for)\s+({_NAME})\s+in\s+({_NAME})\b")
_TICKET = re.compile(rf"(?:^|\n)\s*({_NAME})\s+(?:ticket|incident|request)\b")
_ENV = re.compile(r"\bin\s+(prod(?:uction)?|stage|staging|test|dev(?:elopment)?|qa)\b")
_WORK = re.compile(r"\bfor\s+([\w.-]+(?:\s+[\w.-]+){0,5})\s+(?:under|at)\s+")
_QUOTED_WORK = re.compile(r"""\bworkload\s+["']([^"'\n]{1,120})["']""")
_ALIASES = {"production": "prod", "development": "dev", "staging": "stage"}
_ITEM = rf"{_NAME}(?![\w-]|\.\w|\s*[:=])"
_CONTROL_LIST = rf"{_ITEM}(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+|\s*\+\s*){_ITEM}){{0,8}}"
_CONTROLS = re.compile(rf"\bcontrols?\s*[:=]\s*({_CONTROL_LIST})")
_UNDER = re.compile(rf"\bunder\s+({_CONTROL_LIST})\s+controls?\b")
_UNIT = re.compile(rf"\b(?:the|a)\s+({_NAME})\s+(?:ceiling|quota|cap)\b")
_CONTROL = re.compile(rf"\bcontrols?\s*[:=]\s*({_NAME})")
_REV = re.compile(r"\brev(?:ision)?(?:\s*[:=]\s*|\s+)(\d{1,9})\b")
_TOKENS = re.compile(_NAME)


def _value(label, value):
    return _ALIASES.get(value, value) if label == "environment" else value


def fields(text):
    result = {}
    for key, double, single, word in _LABEL.findall(text):
        key = "environment" if key == "env" else key
        result.setdefault(key, set()).add(_value(key, double or single or word))
    plain = dict(_PAIR.findall(text))
    if {"site", "lane"} <= result.keys() | plain.keys():
        for k, v in plain.items():
            result.setdefault(k, set()).add(v)
    return result


def strip_labels(query, scope):
    """Remove field names and values before counting independent term hits."""
    def pair(match):
        return " " if match[2] in scope.get(match[1], ()) else match[0]

    return _PAIR.sub(pair, _LABEL.sub(" ", query))


def _unlabelled(text):
    """A field value is not evidence for some other missing dimension."""
    return _CONTROL.sub(" ", _LABEL.sub(" ", text))


def requested_controls(query):
    """Bound both the number of slots and work done per candidate."""
    controls = {}
    for pattern in (_CONTROLS, _UNDER):
        for match in pattern.finditer(query):
            for value in _TOKENS.findall(match[1]):
                if value != "and":
                    controls[value] = None
                    if len(controls) > MAX_NOTES:
                        return tuple(controls)
    return tuple(controls)


def revision(text):
    versions = set(_REV.findall(text))
    return int(versions.pop()) if len(versions) == 1 else None


class Scope:
    """Prefer explicit dimensions. Infer prose only from paired, unambiguous cues."""
    def __init__(self, query):
        self.fields = fields(query)
        self.ambiguous = any(len(values) > 1 for values in self.fields.values())
        self.controls = requested_controls(query)
        env = _ENV.search(query)
        place = _PLACE.search(query)
        if env and place and place.end() == env.end():
            self.fields.setdefault("site", {place[1]})
            self.fields.setdefault("environment", {_value("environment", env[1])})
        if "environment" in self.fields:
            if "site" not in self.fields:
                bare = re.search(rf"\bsite\s+({_NAME})\s+(?:in|env|environment|workload|service)\b", query)
                if bare:
                    self.fields["site"] = {bare[1]}
            ticket = _TICKET.search(query)
            if ticket:
                self.fields.setdefault("site", {ticket[1]})
            if "site" in self.fields:
                quoted = _QUOTED_WORK.search(query)
                work = _WORK.search(query) if self.controls else None
                if quoted or work:
                    self.fields.setdefault("workload", {(quoted or work)[1]})
                if quoted and not self.controls:
                    # A named quota can be described with a workload alias.
                    unit = _UNIT.search(query)
                    if unit:
                        self.controls = (unit[1],)
                if quoted:
                    alias = re.search(r"\bon\s+([\w.-]+(?:\s+[\w.-]+){0,5})\?", query)
                    if alias:
                        self.fields["workload"].add(alias[1])
        self.limit = min(MAX_NOTES, len(self.controls)) if self.controls else 2
        self.required = self.fields.keys() & {"site", "environment", "workload", "service"}
        # Site aliases are not inferred. Absence of the sole required site
        # therefore proves a miss. Presence alone never establishes a match.
        sites = self.fields.get("site", ())
        self.site = next(iter(sites)) if len(sites) == 1 else None
        self.phrases = {
            k: [re.compile(r"(?<![\w.-])" + re.escape(v) + r"(?![\w-]|\.\w)")
                for v in self.fields[k] if " " in v]
            for k in self.required}

    def bm25_terms(self):
        """The fact index splits on whitespace. Keep exact field atoms searchable."""
        atoms = [f"control={c}" for c in self.controls]
        for key, values in self.fields.items():
            for value in sorted(values):
                if " " not in value:
                    atoms.append(f"{key}={value}")
                    if key == "environment":
                        atoms.append(f"env={value}")
                    if len(atoms) >= 48:
                        return atoms[:48]
        return atoms

    def check(self, text):
        """Return a reason and whether all requested scope constraints matched."""
        if self.controls and self.ambiguous:
            return "ambiguous", False
        if not self.fields:
            return None, False
        actual = fields(text)
        shared = self.fields.keys() & actual.keys()
        if any(self.fields[k].isdisjoint(actual[k]) for k in shared):
            return "scope_mismatch", False
        if any(len(actual[k]) > 1 and not actual[k] <= self.fields[k] for k in shared):
            return "ambiguous", False
        missing = self.required - shared
        if missing:
            text = _unlabelled(text)
            words = set(_TOKENS.findall(text))
            for k in missing:
                have = {_value(k, w) for w in words} if k == "environment" else words
                if self.fields[k].isdisjoint(have) and not any(p.search(text) for p in self.phrases[k]):
                    return "missing_scope", False
        return None, self.fields.keys() <= shared | missing

    def control(self, text):
        """Do not let an incidental word override a structured label."""
        explicit = _CONTROL.findall(text)
        if len(set(explicit)) > 1:
            return None
        found = set(self.controls).intersection(explicit or _TOKENS.findall(_unlabelled(text)))
        return found.pop() if len(found) == 1 else None
