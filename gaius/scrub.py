"""gaius.scrub: drop-whole credential scrub for session-transcript egress.

Policy: specs/cot-retention-scrub-policy.md, D1 and Q1(a), signed by Princeps J
2026-10-06. A JSONL record that carries credential material is replaced WHOLE by
a tombstone record. So is a record that does not parse: what it holds cannot be
checked as a record, and a cut-off record can carry the reasoning that led up to
a token without the token. Every other record is kept as written. The upload hook
ships a kept record byte-identical; retire.archive_session may still bloat-strip
a kept record and re-serialize it (its strip_bloat transform).

What this replaces is redaction in place (`RE_SECRET_PREFIX.subn(placeholder)`).
Redaction assumes the shapes of a secret can be enumerated. That holds for a
short, structured tool argument and fails for reasoning text, where a secret can
be split across a sentence, paraphrased or described. Drop-whole fails closed;
redact-in-place fails open and looks clean.

ONE semantics on every egress path: hooks/gaius-scrub-upload (the Stop hook and
the nightly) and retire.archive_session both call scrub_jsonl_bytes(). Keep it
that way. A second scrubber is a second policy.

The matcher is IMPORTED, never copied, so it cannot drift from its sources:

  * gaius.extract.RE_SECRET_PREFIX, the vendor-shape predicate the corpus already
    drops on;
  * every entry of gaius.telemetry._REDACT_PATTERNS. D1 requires a superset of
    that list, so all of it is here.

That includes the `name = value` assignment entry (`api_key=…`, `token: …`). It
keys on a name and takes any 6+ character value, so most of its hits are not
secrets (a `$VAR` reference, code, a path). It is still credential material by
telemetry's own rule: redact_args() replaces the whole match with
`name=[REDACTED]`, so the value is what it removes. It is also the only entry
that catches a bare, unprefixed key handed over as `api_key: <value>`, which is
how the orchestrator key reached transcripts. Narrowing it is a policy amendment
for J (spec Q1 status), not a default. _SENSITIVE_KEY_RE is not in that list and
stays out: it masks by key name alone, and 24.4% of records carry a matching key
somewhere (every `usage` block's `input_tokens`).

Every pattern is searched in several VIEWS of the record: the raw line, exactly
as written, and each level of a lenient JSON unescape of that line. The views
exist because escaping hides shapes:

  * `\\nBearer …`: the `n` of the escape is a word character, so a `\\b`-anchored
    pattern finds no boundary before the token in the raw line;
  * `\\u0041`: any writer may escape any character, a printable one inside a
    token included, which splits the token in the raw line;
  * a tool output that is itself JSON (a `cat` of a .json file, an API body, a
    grep of another transcript line) is escaped twice, so one decode is not
    enough.

The unescape works on the raw text and never needs the record to parse, so a
record json.loads rejects or collapses (cut off mid-write, a duplicate key, a
BOM, two objects on one line) is searched exactly like a well-formed one.

A tombstone keeps only the structural scalars that link records (CHAIN_KEYS), each
only if it is a short scalar that does not itself match. It never carries
message, content, toolUseResult, summary or any other free text. Line count is
preserved, so parentUuid chains stay walkable and viewers keep their alignment.
"""
import json
import math
import re
import sys
from collections import Counter

from gaius.extract import RE_SECRET_PREFIX
from gaius.telemetry import _REDACT_PATTERNS

POLICY = "cot-retention-scrub-policy Q1(a)"
MARKER_KEY = "gaius_scrub"
MARKER = {"action": "dropped-whole", "reason": "credential", "policy": POLICY}
MARKER_UNPARSEABLE = {"action": "dropped-whole", "reason": "unparseable", "policy": POLICY}

# Structural scalars that link transcript records, from a key-name survey of the
# local corpus on 2026-10-07. Identity and kind: type, subtype. The
# parent chain: uuid, parentUuid, logicalParentUuid (compaction boundary),
# leafUuid (last-prompt). Session and agent scope: sessionId, session_id,
# agentId, isSidechain. Order: timestamp, ts, apiBlockIndex. Grouping and
# tool links: requestId, promptId, messageId, snapshotMessageId, toolUseID,
# sourceToolUseID, sourceToolAssistantUUID. Viewer flag: isMeta.
#
# NOT kept: isCompactSummary and isVisibleInTranscriptOnly (which only appears
# with it). gaius retire marks a session compacted on ANY record with a truthy
# isCompactSummary, before it looks for content, and then mines nothing else from
# that session. A tombstone that claimed the flag would cost the whole session
# instead of the one dropped turn.
CHAIN_KEYS = (
    "type", "subtype",
    "uuid", "parentUuid", "logicalParentUuid", "leafUuid",
    "sessionId", "session_id", "agentId", "isSidechain",
    "timestamp", "ts", "apiBlockIndex",
    "requestId", "promptId", "messageId", "snapshotMessageId",
    "toolUseID", "sourceToolUseID", "sourceToolAssistantUUID",
    "isMeta",
)
# A kept string longer than this is not an id, a timestamp or an enum.
MAX_KEPT_LEN = 128
# A kept integer is an index. Anything outside a signed 64-bit range is not.
MAX_KEPT_INT = 2 ** 63
# Unescape levels searched before a record counts as a hit anyway. Each level
# halves a run of backslashes, so 16 levels covers a run of 65,536. No writer
# nests JSON that deep; a record that does is dropped, not shipped unread.
MAX_UNESCAPE_LEVELS = 16


def _hint(src, width=24):
    """A readable label from a regex source: its literal characters only.

    Character classes, counted quantifiers, zero-width escapes, lookarounds and
    group syntax are dropped, so `gh[pousr]_[A-Za-z0-9]{20,}` reads `gh_`. Labels
    name a pattern for the counts; they never carry matched text.
    """
    out, i, n = [], 0, len(src)
    hidden = 0                             # depth inside a lookaround
    while i < n:
        c = src[i]
        if c == "\\" and i + 1 < n:
            nxt = src[i + 1]
            if nxt not in "bBsSdDwWAZ" and not hidden:
                out.append(nxt)
            i += 2
            continue
        if c == "[":
            i += 1
            if i < n and src[i] == "^":
                i += 1
            if i < n and src[i] == "]":
                i += 1
            while i < n and src[i] != "]":
                i += 2 if src[i] == "\\" else 1
            i += 1
            continue
        if c == "{":
            j = src.find("}", i)
            i = n if j < 0 else j + 1
            continue
        if c == "(" and i + 1 < n and src[i + 1] == "?":
            j = i + 2
            while j < n and src[j].isalpha():
                j += 1
            if j < n and src[j] == ")":   # inline flags, e.g. (?i)
                i = j + 1
                continue
            # A lookaround matches no text, so its literals name nothing: the
            # run guards in RE_SECRET_PREFIX would otherwise label terraform "AKIA".
            if hidden or src[i + 2:i + 3] in ("=", "!") or src[i + 2:i + 4] in ("<=", "<!"):
                hidden += 1
            i += 3                         # (?: (?! (?=
            continue
        if c in "()*+?":
            if hidden and c in "()":
                hidden += 1 if c == "(" else -1
            i += 1
            continue
        if not hidden:
            out.append(c)
        i += 1
    return "".join(out)[:width] or "?"


def _top_level_alternatives(pattern):
    """Split a compiled `(a|b|c)` regex into its top-level alternatives.

    Used for LABELS only. The drop decision always runs the live, imported
    RE_SECRET_PREFIX itself, so a split that went wrong costs a label, never a
    missed credential.
    """
    src = pattern.pattern

    def scan(s):
        depth, in_class, i, cuts, close_at = 0, False, 0, [], {}
        while i < len(s):
            c = s[i]
            if c == "\\":
                i += 2
                continue
            if in_class:
                if c == "]":
                    in_class = False
            elif c == "[":
                in_class = True
                if s[i + 1:i + 2] == "^":
                    i += 1
                if s[i + 1:i + 2] == "]":
                    i += 1
            elif c == "(":
                depth += 1
            elif c == ")":
                depth -= 1
                if depth == 0:
                    close_at[i] = True
            elif c == "|" and depth == 0:
                cuts.append(i)
            i += 1
        return cuts, close_at

    body = src
    if src.startswith("(") and not src.startswith("(?"):
        _, close_at = scan(src)
        if len(src) - 1 in close_at and min(close_at) == len(src) - 1:
            body = src[1:-1]
    cuts, _ = scan(body)
    parts, start = [], 0
    for cut in cuts + [len(body)]:
        parts.append(body[start:cut])
        start = cut + 1
    return [re.compile(p, pattern.flags) for p in parts]


# The patterns that DECIDE a drop. Imported objects, never copies.
DROP_PATTERNS = (RE_SECRET_PREFIX,) + tuple(_REDACT_PATTERNS)

# Labelled patterns for the counts. prefix.NN is the NN-th alternative of
# RE_SECRET_PREFIX; telemetry.NN is the NN-th entry of _REDACT_PATTERNS.
LABELS = tuple(
    [(f"prefix.{i:02d}:{_hint(p.pattern)}", p)
     for i, p in enumerate(_top_level_alternatives(RE_SECRET_PREFIX))]
    + [(f"telemetry.{i:02d}:{_hint(p.pattern)}", p)
       for i, p in enumerate(_REDACT_PATTERNS)]
)

_ENUM = re.compile(r"[a-z][a-z0-9_-]{0,40}")
_UNPARSEABLE = object()

# One JSON escape: \uXXXX, or a backslash and any one character. Lenient on
# purpose: an escape JSON would reject (`\x`, a short `\u`) reads as the
# character after the backslash, so a malformed record is still searched.
_ESCAPE = re.compile(r"\\(u[0-9a-fA-F]{4}|.)", re.S)
_ESCAPE_CHARS = {"n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f"}


def _unescape_one(m):
    e = m.group(1)
    if len(e) == 5:
        return chr(int(e[1:], 16))
    return _ESCAPE_CHARS.get(e, e)


def _unescape_once(text):
    """One level of lenient JSON unescaping. Never raises."""
    return _ESCAPE.sub(_unescape_one, text)


def _views(body):
    """(views, too_deep): the raw line, then each unescape level of it.

    Stops when a level holds no escape. too_deep is True when escapes are still
    left after MAX_UNESCAPE_LEVELS levels.
    """
    views, text = [body], body
    for _ in range(MAX_UNESCAPE_LEVELS):
        if "\\" not in text:
            return views, False
        nxt = _unescape_once(text)
        if nxt == text:            # a lone trailing backslash: nothing left to decode
            return views, False
        views.append(nxt)
        text = nxt
    return views, "\\" in text and _unescape_once(text) != text


def _parse(body):
    try:
        return json.loads(body)
    except (ValueError, RecursionError):
        return _UNPARSEABLE


def _search(text, patterns):
    return any(p.search(text) for p in patterns)


def has_credential_line(body):
    """Does this record carry credential material in any view of it?

    DROP_PATTERNS is looked up on every call, never captured, so a test that
    narrows the matcher sees its narrowed matcher used.
    """
    views, too_deep = _views(body)
    return too_deep or any(_search(v, DROP_PATTERNS) for v in views)


def labels_for(body):
    """Labels of every pattern that hits this record, in any view. Counts only."""
    views, too_deep = _views(body)
    hits = [label for label, p in LABELS if any(p.search(v) for v in views)]
    if too_deep:
        hits.append("escaped-too-deep")
    return hits or ["unlabelled"]


def record_type(parsed):
    """A count-safe name for a record's kind: an enum-shaped `type`, else a bucket."""
    if parsed is _UNPARSEABLE:
        return "<non-json>"
    if not isinstance(parsed, dict):
        return "<non-object>"
    t = parsed.get("type")
    if not isinstance(t, str):
        return "<untyped>"
    if _ENUM.fullmatch(t) and not _search(t, DROP_PATTERNS):
        return t
    return "<other>"


def _keepable(value):
    if value is None or isinstance(value, bool):
        return True
    if isinstance(value, int):
        return -MAX_KEPT_INT <= value < MAX_KEPT_INT
    if isinstance(value, float):
        return math.isfinite(value)       # NaN/Infinity would make the tombstone invalid JSON
    if isinstance(value, str):
        return len(value) <= MAX_KEPT_LEN and not _search(value, DROP_PATTERNS)
    return False


def _minimal(marker):
    return json.dumps({MARKER_KEY: marker}, separators=(",", ":"))


_MINIMAL_TOMBSTONE = _minimal(MARKER)
_MINIMAL_UNPARSEABLE = _minimal(MARKER_UNPARSEABLE)


def tombstone(parsed, marker=MARKER):
    """The record that replaces a dropped one: chain scalars plus the marker.

    ensure_ascii, so a tombstone is always plain-ASCII JSON whatever survived.
    The finished line is checked against the matcher once more; anything that
    still hits falls back to the marker alone.
    """
    if not isinstance(parsed, dict):
        return _minimal(marker)
    kept = {k: parsed[k] for k in CHAIN_KEYS if k in parsed and _keepable(parsed[k])}
    kept[MARKER_KEY] = marker
    line = json.dumps(kept, separators=(",", ":"))
    if has_credential_line(line):
        return _minimal(marker)
    return line


def new_stats():
    return {"records": 0, "dropped": 0, "transformed": 0, "unparseable": 0,
            "by_label": Counter(), "by_type": Counter()}


def scrub_line(line, stats=None, transform=None):
    """One JSONL record in (no trailing newline), one record out.

    A record that matches, or does not parse, is replaced by tombstone(). Any
    other record leaves byte-identical, or as transform(record) when a transform
    is given and changes it. The drop decision is taken on the ORIGINAL record
    and again on the transformed one: a transform that truncates (strip_bloat)
    can cut a token below the matcher's length floor, and the record must not
    ship for that.
    """
    body, cr = (line[:-1], "\r") if line.endswith("\r") else (line, "")
    if not body.strip():
        return line
    if stats is not None:
        stats["records"] += 1
    parsed = _parse(body)
    unparseable = parsed is _UNPARSEABLE
    hit = has_credential_line(body)
    out = body
    if not hit and not unparseable and transform is not None:
        out = transform(body)
        if out != body:
            hit = has_credential_line(out)
    if not hit and not unparseable:
        if stats is not None and out != body:
            stats["transformed"] += 1
        return out + cr
    if stats is not None:
        stats["dropped"] += 1
        stats["unparseable"] += unparseable
        if hit:
            labels = labels_for(body)
            if labels == ["unlabelled"] and out != body:
                labels = labels_for(out)
        else:
            labels = ["unparseable"]
        stats["by_label"].update(labels)
        stats["by_type"][record_type(parsed)] += 1
    return tombstone(parsed, MARKER if hit else MARKER_UNPARSEABLE) + cr


def scrub_jsonl(text, transform=None):
    """The shared function: JSONL text in, (scrubbed text, stats) out.

    Records are split on "\\n" only. str.splitlines() would also split on
    U+2028 and the other separators JSON.stringify leaves raw inside strings,
    cutting one record into several.
    """
    stats = new_stats()
    lines = text.split("\n")
    out = [scrub_line(ln, stats, transform) for ln in lines]
    return "\n".join(out), stats


def scrub_jsonl_bytes(data, transform=None):
    """scrub_jsonl over bytes. surrogateescape round-trips any byte, so a record
    that is kept leaves byte-identical even when it is not valid UTF-8."""
    text, stats = scrub_jsonl(data.decode("utf-8", "surrogateescape"), transform)
    return text.encode("utf-8", "surrogateescape"), stats


def stats_json(stats):
    return {k: (dict(v.most_common()) if isinstance(v, Counter) else v)
            for k, v in stats.items()}


# Fail at import, not at upload, if a marker itself would ever be dropped.
if has_credential_line(_MINIMAL_TOMBSTONE) or has_credential_line(_MINIMAL_UNPARSEABLE):  # pragma: no cover
    raise ImportError("gaius.scrub: the tombstone marker matches the credential matcher")


def _main(argv):
    """`python -m gaius.scrub --dry-run PATH...`: counts over JSONL files, read-only.

    Writes nothing and prints counts only: files, records, drops, and drops by
    pattern label and by record type. Never a matched value, never line content.
    Walks the way the upload hook's `find -name '*.jsonl' -type f` does: regular
    files only, no symlink followed. ~/.claude/projects/<p>/memory is a symlink
    into the memory repo, which the hook never ships.
    """
    import argparse
    import os
    import pathlib

    ap = argparse.ArgumentParser(prog="python -m gaius.scrub")
    ap.add_argument("--dry-run", action="store_true", required=True,
                    help="measure only; nothing is written (the only mode)")
    ap.add_argument("paths", nargs="+")
    args = ap.parse_args(argv)
    total = new_stats()
    files = unreadable = 0
    for root in args.paths:
        rp = pathlib.Path(root).expanduser()
        if rp.is_file():
            candidates = [rp]
        else:
            candidates = sorted(pathlib.Path(d) / f
                                for d, _, fs in os.walk(rp, followlinks=False)
                                for f in fs if f.endswith(".jsonl"))
            candidates = [p for p in candidates if not p.is_symlink()]
        for p in candidates:
            if not p.is_file():
                continue
            try:
                data = p.read_bytes()
            except OSError:
                unreadable += 1
                continue
            _, st = scrub_jsonl_bytes(data)
            files += 1
            for k in ("records", "dropped", "transformed", "unparseable"):
                total[k] += st[k]
            total["by_label"].update(st["by_label"])
            total["by_type"].update(st["by_type"])
    report = {"files": files, "unreadable": unreadable, **stats_json(total)}
    report["drop_rate"] = round(total["dropped"] / total["records"], 6) if total["records"] else 0.0
    json.dump(report, sys.stdout, indent=1, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
