"""Drop-whole at upload: cot-retention-scrub-policy Q1(a), signed by J 2026-10-06.

A session-JSONL record that carries credential material leaves the workstation as
a TOMBSTONE: the scalars that link records, plus a marker, and nothing else. So
does a record that does not parse. Every other record leaves byte-identical on the
upload path (the archive path may still bloat-strip it). These tests pin both
halves and the parts that make the result usable:

  * every MUST_DROP shape from test_credential_drop, embedded in a realistic
    Claude Code record, is tombstoned, and the tombstone carries no secret;
  * every MUST_KEEP line (leak prose, git SHA, image digest, UUID) is untouched;
  * a tombstone keeps the chain keys, parses, and never copies free text;
  * line count and order survive, so parentUuid chains stay walkable;
  * the matcher is RE_SECRET_PREFIX united with every entry of
    telemetry._REDACT_PATTERNS (D1: a superset), IMPORTED, so neither side can
    drift;
  * a record that does not parse is tombstoned too, and escaping (one level or
    several, `\\n`, `\\t`, `\\u`) never hides a shape from the matcher;
  * the upload hook's canary and this module agree byte-for-byte.

Fixture secrets are written prefix + body so hosted secret scanners do not block a
push. Keep new ones in that form.
"""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from gaius import extract, scrub, telemetry
from gaius.scrub import (
    CHAIN_KEYS, MARKER, MARKER_KEY, MARKER_UNPARSEABLE, has_credential_line,
    scrub_jsonl, scrub_jsonl_bytes, tombstone,
)
from tests.test_credential_drop import MUST_DROP, MUST_KEEP, SK_CASES

SESSION = "5f0c2a7e-1d3b-4c8a-9e21-6b7d0f4a3c19"


def _assistant(text, uuid="u-2", parent="u-1", thinking=False):
    """A Claude Code assistant record, shaped like the real ones."""
    block = ({"type": "thinking", "thinking": text, "signature": "EqQBCkYIBxgCKkB"}
             if thinking else {"type": "text", "text": text})
    return json.dumps({
        "parentUuid": parent, "isSidechain": False, "userType": "external",
        "cwd": "/tmp/example-project", "sessionId": SESSION, "version": "2.1.287",
        "gitBranch": "main",
        "message": {"id": "msg_01AbCdEf", "type": "message", "role": "assistant",
                    "model": "claude-opus-5-5", "content": [block],
                    "usage": {"input_tokens": 3, "output_tokens": 9,
                              "cache_creation_input_tokens": 0}},
        "requestId": "req_011CSxYz", "type": "assistant", "uuid": uuid,
        "timestamp": "2026-10-07T04:12:33.120Z",
    }, separators=(",", ":"), ensure_ascii=False)


def _tool_result(stdout, uuid="u-3", parent="u-2"):
    """A Claude Code user record carrying a Bash tool result."""
    return json.dumps({
        "parentUuid": parent, "isSidechain": False, "userType": "external",
        "cwd": "/tmp/example-project", "sessionId": SESSION, "version": "2.1.287",
        "type": "user",
        "message": {"role": "user", "content": [{
            "tool_use_id": "toolu_01Qw", "type": "tool_result", "content": stdout,
            "is_error": False}]},
        "uuid": uuid, "timestamp": "2026-10-07T04:12:35.004Z",
        "toolUseResult": {"stdout": stdout, "stderr": "", "interrupted": False},
        "sourceToolAssistantUUID": parent,
    }, separators=(",", ":"), ensure_ascii=False)


def _scrub_one(line):
    out, stats = scrub_jsonl(line + "\n")
    assert out.endswith("\n") and out.count("\n") == 1
    return out[:-1], stats


def _assert_tombstone(out, secret, original):
    rec = json.loads(out)
    assert rec[MARKER_KEY] == MARKER
    assert secret not in out
    for free in ("message", "content", "toolUseResult", "summary", "cwd", "gitBranch"):
        assert free not in rec, f"tombstone copied free-text field {free!r}"
    src = json.loads(original)
    for k in CHAIN_KEYS:
        if k in src:
            assert rec.get(k) == src[k], f"chain key {k!r} lost"
    return rec


# ── MUST_DROP: every shape, three carriers ───────────────────────────────────

@pytest.mark.parametrize("secret", MUST_DROP)
def test_must_drop_in_assistant_text_is_tombstoned(secret):
    line = _assistant(f"The push failed. The token in play was {secret} and that broke it.")
    out, stats = _scrub_one(line)
    _assert_tombstone(out, secret, line)
    assert stats["dropped"] == 1 and stats["records"] == 1


@pytest.mark.parametrize("secret", MUST_DROP)
def test_must_drop_in_thinking_is_tombstoned(secret):
    line = _assistant(f"Reasoning: the value {secret} is what the runner sent.", thinking=True)
    out, _ = _scrub_one(line)
    _assert_tombstone(out, secret, line)


@pytest.mark.parametrize("secret", MUST_DROP)
def test_must_drop_at_the_start_of_a_tool_output_line_is_tombstoned(secret):
    # "\n" + secret: in the raw JSON the token follows the escape `\n`.
    line = _tool_result(f"$ cat creds\n{secret}\nexit 0")
    out, _ = _scrub_one(line)
    _assert_tombstone(out, secret, line)


# ── MUST_KEEP: byte-identical ────────────────────────────────────────────────

@pytest.mark.parametrize("prose", MUST_KEEP)
def test_must_keep_assistant_record_is_byte_identical(prose):
    line = _assistant(prose)
    out, stats = _scrub_one(line)
    assert out == line
    assert stats["dropped"] == 0


@pytest.mark.parametrize("prose", MUST_KEEP)
def test_must_keep_tool_output_is_byte_identical(prose):
    line = _tool_result(f"log:\n{prose}\n")
    assert _scrub_one(line)[0] == line


@pytest.mark.parametrize("text", SK_CASES)
def test_sk_key_in_any_context_is_tombstoned(text):
    # The sk- left edge keeps task-/disk-/risk- ids (MUST_KEEP) and must still
    # drop a key after a quote, a space, `=`, `(` or an escape.
    line = _tool_result(f"$ run\n{text}\nexit 0")
    out, _ = _scrub_one(line)
    _assert_tombstone(out, text, line)
    assert "FAKEfake" not in out


# ── The union: RE_SECRET_PREFIX + telemetry._REDACT_PATTERNS ─────────────────

# Shapes RE_SECRET_PREFIX misses and a telemetry value shape catches. Each one
# proves the telemetry half of the union is live.
TELEMETRY_ONLY = [
    "Authorization: Bearer " + "Zq3Lm8Vb2nXc7Rt5Yw1Hk9",                  # bearer
    "short pat " + "ghp_" + "A1b2C3d4E5f6",                              # gh, 8-19 chars
    "node key " + "tskey-" + "kXyZ0123456789ab",                         # tskey, generic
    "jwt " + "eyJ" + "hbGciOiJIUzI1" + ".eyJzdWIiOiIxMjM0" + ".abcdefgh",  # JWT, short header
]
# The same tokens with nothing in front, so whatever precedes them in a fixture
# (an escape) decides whether a \b-anchored shape sees a boundary.
TELEMETRY_ONLY_BARE = [
    "Bearer " + "Zq3Lm8Vb2nXc7Rt5Yw1Hk9",
    "ghp_" + "A1b2C3d4E5f6",
    "tskey-" + "kXyZ0123456789ab",
    "eyJ" + "hbGciOiJIUzI1" + ".eyJzdWIiOiIxMjM0" + ".abcdefgh",
]


@pytest.mark.parametrize("text", TELEMETRY_ONLY)
def test_telemetry_value_shapes_are_in_the_matcher(text):
    assert not extract.RE_SECRET_PREFIX.search(text), "fixture is not telemetry-only"
    line = _assistant(text)
    out, _ = _scrub_one(line)
    rec = json.loads(out)
    assert rec[MARKER_KEY] == MARKER


def test_matcher_is_imported_not_copied():
    """Identity, not equality: a pasted copy of either source would drift.

    D1 (signed 2026-10-06): a reasoning-trace filter must use a SUPERSET of
    telemetry._REDACT_PATTERNS. Every entry is in, by identity, and nothing
    that neither source owns.
    """
    assert scrub.DROP_PATTERNS[0] is extract.RE_SECRET_PREFIX
    assert telemetry._REDACT_PATTERNS, "telemetry._REDACT_PATTERNS is empty"
    for p in telemetry._REDACT_PATTERNS:
        assert any(p is q for q in scrub.DROP_PATTERNS), f"telemetry entry missing: {p.pattern[:30]}"
    owned = [extract.RE_SECRET_PREFIX, *telemetry._REDACT_PATTERNS]
    for q in scrub.DROP_PATTERNS:
        assert any(q is p for p in owned), "matcher carries a pattern no source owns"


def test_key_assignment_entry_is_in_the_matcher():
    """The `name = value` entry is credential material by telemetry's own rule.

    redact_args() replaces the whole match with `name=[REDACTED]`: the VALUE is
    what it removes. Leaving the entry out would make this filter a subset of
    _REDACT_PATTERNS, which D1 forbids.
    """
    grouped = [p for p in telemetry._REDACT_PATTERNS if p.groups > 0]
    assert grouped, "the assignment entry vanished; revisit D1 coverage"
    samples = ("password=hunter2xyz", "AWS_SECRET_ACCESS_KEY=hunter2xyz")
    for p in grouped:
        assert any(p is q for q in scrub.DROP_PATTERNS)
        assert any(p.search(s) for s in samples), "not a name=value pattern any more"
    for s in samples:
        assert "[REDACTED]" in telemetry.redact_args({"cmd": s})


# A bare, unprefixed 43-character key, the shape of the orchestrator key that
# reached transcripts on 2026-10-06. No vendor prefix, so only the assignment
# entry can see it. Built at run time from two halves.
_BARE_KEY = "Xq7vR2mL9pK4tW8nB3cF6hJ1" + "sD5gZ0yA2eU7iO4kQ9rT3x"


@pytest.mark.parametrize("text", [
    "set password=hunter2xyz in the fixture",
    "token: placeholder-value",
    "export API_KEY=" + "q8Wn3Kd7Lp2Xz5Rv9Tb4Hm1",
    "the orchestrator wants api_key: " + _BARE_KEY,
    "curl -H 'apikey=" + _BARE_KEY + "'",
])
def test_key_assignment_drops_whole(text):
    """D1 as signed: the assignment entry decides a drop like any other entry.

    The spec's Q1 status records what this costs (most hits are references,
    code or paths) and that narrowing it is J's call, as a policy amendment.
    """
    assert not extract.RE_SECRET_PREFIX.search(text), "fixture is not assignment-only"
    out, stats = _scrub_one(_assistant(text))
    assert json.loads(out)[MARKER_KEY] == MARKER
    assert stats["dropped"] == 1
    assert any(lb.startswith("telemetry.10:") for lb in stats["by_label"])


def test_assignment_without_a_value_is_kept():
    """No 6+ character value after the name: nothing to drop."""
    line = _assistant("rotate the token: done; password = ok")
    assert _scrub_one(line)[0] == line


# ── The unescaped views ──────────────────────────────────────────────────────

def _raw_misses(line):
    return not any(p.search(line) for p in scrub.DROP_PATTERNS)


@pytest.mark.parametrize("token", TELEMETRY_ONLY_BARE)
@pytest.mark.parametrize("sep", ["\n", "\t", "\r", "→"], ids=["nl", "tab", "cr", "u-escape"])
def test_unescaped_view_catches_what_json_escaping_hides(token, sep):
    """`\\n`, `\\t`, `\\r` or a `\\uXXXX` escape right before a token: the last
    character of the escape is a word character, so a `\\b`-anchored shape finds
    no boundary in the raw line. ensure_ascii (Python's json.dumps, which the
    archive transform uses) writes the arrow as `\\u2192`. Asserting the raw line
    misses proves the unescaped view is what caught it.
    """
    stdout = f"build log:{sep}{token}{sep}ok"
    line = json.dumps({"type": "user", "uuid": "u-3", "parentUuid": "u-2",
                       "toolUseResult": {"stdout": stdout}}, separators=(",", ":"))
    assert _raw_misses(line), "raw view already catches it"
    out, _ = _scrub_one(line)
    assert json.loads(out)[MARKER_KEY] == MARKER


def test_views_of_a_line_without_escapes_is_the_line_alone():
    line = '{"type":"user","uuid":"u-9","message":{"content":"plain words only"}}'
    assert scrub._views(line) == ([line], False)
    assert has_credential_line(line) is False


def test_u_escape_of_a_printable_character_cannot_split_a_token():
    """Any writer may escape any character. `\\u0067hp_…` is `ghp_…`."""
    for secret in (MUST_DROP[0], "sk-ant-api03-" + "x9Y8z7W6v5U4t3S2r1Q0p9O8n7M6l5K4j3I2h1G0f9E8d7C6b5A4"):
        hidden = "\\u%04x" % ord(secret[0]) + secret[1:]
        line = '{"type":"user","uuid":"u-1","message":{"content":"token ' + hidden + ' end"}}'
        assert _raw_misses(line), "fixture: raw view must not see the token"
        assert json.loads(line)["message"]["content"] == f"token {secret} end"
        assert json.loads(_scrub_one(line)[0])[MARKER_KEY] == MARKER


@pytest.mark.parametrize("depth", [2, 3, 5])
def test_token_escaped_several_levels_deep_is_found(depth):
    """A tool output that is itself JSON (a `cat` of a .json, an API body, a grep
    of another transcript line) is escaped twice; a nested one more often."""
    payload = f"HTTP 401\n{TELEMETRY_ONLY_BARE[0]}\n"
    for _ in range(depth - 1):
        payload = json.dumps({"body": payload})
    line = _tool_result(payload)
    assert _raw_misses(line)
    assert json.loads(_scrub_one(line)[0])[MARKER_KEY] == MARKER


def test_clean_record_escaped_several_levels_deep_is_kept_byte_identical():
    payload = "log:\n" + MUST_KEEP[3] + "\n"
    for _ in range(4):
        payload = json.dumps({"body": payload})
    line = _tool_result(payload)
    out, stats = _scrub_one(line)
    assert out == line and stats["dropped"] == 0


def test_escapes_left_after_the_level_cap_drop_the_record():
    """`\\u005c` decodes to a backslash, so a chain of them peels one level at a
    time. Past MAX_UNESCAPE_LEVELS the record is dropped, not shipped unread."""
    deep = "\\n"
    for _ in range(scrub.MAX_UNESCAPE_LEVELS + 1):
        deep = deep.replace("\\", "\\u005c")
    line = '{"type":"user","uuid":"u-1","message":{"content":"x ' + deep + ' y"}}'
    views, too_deep = scrub._views(line)
    assert too_deep and len(views) == scrub.MAX_UNESCAPE_LEVELS + 1
    out, stats = _scrub_one(line)
    assert json.loads(out)[MARKER_KEY] == MARKER
    assert "escaped-too-deep" in stats["by_label"]


# ── Records that do not parse: fail closed ───────────────────────────────────

@pytest.mark.parametrize("token", TELEMETRY_ONLY_BARE)
def test_record_cut_mid_write_after_an_escaped_token_is_dropped(token):
    full = _tool_result(f"HTTP/1.1 401\n{token}\nmore output here and here and here")
    torn = full[:full.index("more output") + 20]
    assert scrub._parse(torn) is scrub._UNPARSEABLE
    out, stats = _scrub_one(torn)
    assert token not in out and token.split()[-1] not in out
    assert json.loads(out)[MARKER_KEY]["action"] == "dropped-whole"
    assert stats["dropped"] == 1


def test_record_cut_before_its_token_still_drops_the_reasoning_before_it():
    """The complete record is dropped (it carries a token). Cut just before the
    token, it would ship the paraphrase that led up to it. Unparseable means
    dropped, whatever the cut left behind."""
    secret = MUST_DROP[0]
    full = _assistant(f"the vault password is the old one, then the push used {secret} again",
                      thinking=True)
    torn = full[:full.index(secret)]
    assert not has_credential_line(torn), "fixture: the cut copy must carry no shape"
    out, stats = _scrub_one(torn)
    assert json.loads(out) == {MARKER_KEY: MARKER_UNPARSEABLE}
    assert "vault password" not in out
    assert stats["unparseable"] == 1 and stats["by_label"] == {"unparseable": 1}
    assert stats["by_type"] == {"<non-json>": 1}


def test_unparseable_clean_line_is_tombstoned_too():
    out, stats = _scrub_one("plain text that is not a record")
    assert json.loads(out) == {MARKER_KEY: MARKER_UNPARSEABLE}
    assert stats["dropped"] == 1 and stats["unparseable"] == 1


def _bearer_record():
    return _tool_result(f"x\n{TELEMETRY_ONLY_BARE[0]}\ny")


@pytest.mark.parametrize("make", [
    # json.loads keeps the LAST value of a duplicate key, so a parsed view would
    # never see the first one.
    lambda: _bearer_record()[:-1] + ',"toolUseResult":{"stdout":"clean"},"message":{"content":"clean"}}',
    lambda: "﻿" + _bearer_record(),                                   # BOM
    lambda: _bearer_record() + _tool_result("clean"),                      # two objects, newline lost
    lambda: _bearer_record().replace('"x', '"\tx', 1),                     # raw TAB in a string
    lambda: _bearer_record()[:-1] + ',"n":' + "9" * 4301 + "}",            # int past the digit limit
    lambda: _bearer_record()[:-1] + ',"d":' + "[" * 20000 + "]" * 20000 + "}",  # nesting past the stack
], ids=["duplicate-key", "bom", "two-objects", "raw-tab", "big-int", "deep-nesting"])
def test_records_json_rejects_or_collapses_are_still_searched(make):
    line = make()
    assert _raw_misses(line), "fixture: raw view must not see the token"
    out, stats = _scrub_one(line)
    assert json.loads(out)[MARKER_KEY]["action"] == "dropped-whole"
    assert TELEMETRY_ONLY_BARE[0].split()[-1] not in out


def test_duplicate_key_is_dropped_as_credential_not_as_unparseable():
    """The duplicate-key record parses; the token is found by the views, not by
    the fail-closed rule, so the marker says why."""
    line = _bearer_record()[:-1] + ',"toolUseResult":{"stdout":"clean"},"message":{"content":"clean"}}'
    assert scrub._parse(line) is not scrub._UNPARSEABLE
    assert json.loads(_scrub_one(line)[0])[MARKER_KEY] == MARKER


# ── Tombstone shape ──────────────────────────────────────────────────────────

def _every_chain_key_record(secret):
    rec = {
        "type": "system", "subtype": "compact_boundary", "uuid": "u-5",
        "parentUuid": "u-4", "logicalParentUuid": "u-3", "leafUuid": "u-2",
        "sessionId": SESSION, "session_id": SESSION, "agentId": "a1b2c3d4e5f6",
        "isSidechain": True, "timestamp": "2026-10-07T04:12:33.120Z",
        "ts": "2026-10-07T04:12:33Z", "apiBlockIndex": 2, "requestId": "req_011CSxYz",
        "promptId": "p-1", "messageId": "m-1", "snapshotMessageId": "m-0",
        "toolUseID": "toolu_01Qw", "sourceToolUseID": "toolu_01Qv",
        "sourceToolAssistantUUID": "u-4", "isMeta": False, "isCompactSummary": True,
        "isVisibleInTranscriptOnly": True,
        # free text that must never survive
        "message": {"content": f"summary mentions {secret}"},
        "content": "x", "toolUseResult": {"stdout": "y"}, "summary": "z",
        "cwd": "/tmp/example-project", "gitBranch": "main", "slug": "quiet-river",
        "lastPrompt": "do the thing", "aiTitle": "a title",
    }
    return rec


def test_tombstone_keeps_exactly_the_chain_keys():
    secret = MUST_DROP[0]
    src = _every_chain_key_record(secret)
    out, _ = _scrub_one(json.dumps(src))
    rec = json.loads(out)
    assert set(rec) == set(CHAIN_KEYS) | {MARKER_KEY}
    for k in CHAIN_KEYS:
        assert rec[k] == src[k]


# Pinned as literals, not read back from the module: a test that compares the
# tombstone with CHAIN_KEYS itself passes whatever CHAIN_KEYS becomes.
# Consumers: the D8 Mind page index reads timestamp (firstTs/lastTs); viewers
# walk uuid/parentUuid; gaius retire groups by sessionId.
EXPECTED_CHAIN_KEYS = (
    "type", "subtype",
    "uuid", "parentUuid", "logicalParentUuid", "leafUuid",
    "sessionId", "session_id", "agentId", "isSidechain",
    "timestamp", "ts", "apiBlockIndex",
    "requestId", "promptId", "messageId", "snapshotMessageId",
    "toolUseID", "sourceToolUseID", "sourceToolAssistantUUID",
    "isMeta",
)


def test_chain_keys_are_exactly_the_pinned_set():
    assert CHAIN_KEYS == EXPECTED_CHAIN_KEYS
    src = _every_chain_key_record(MUST_DROP[0])
    rec = json.loads(_scrub_one(json.dumps(src))[0])
    assert set(rec) == set(EXPECTED_CHAIN_KEYS) | {MARKER_KEY}


def test_tombstone_never_claims_a_compact_summary():
    """gaius retire marks a session compacted on ANY record whose
    isCompactSummary is truthy, before it looks for content, and then mines
    nothing else from it. A tombstone that kept the flag would cost the whole
    session, not the one dropped turn."""
    src = _every_chain_key_record(MUST_DROP[0])
    out = _scrub_one(json.dumps(src))[0]
    assert "isCompactSummary" not in out and "isVisibleInTranscriptOnly" not in out
    from gaius.extract import classify_entry
    assert classify_entry(json.loads(out))[0] != "compaction_summary"


def test_tombstone_skips_chain_values_that_are_long_nested_or_matching():
    secret = MUST_DROP[0]
    src = {"type": secret, "uuid": "u" * 129, "requestId": "r" * 128,
           "parentUuid": {"nested": "u-1"}, "sessionId": SESSION,
           "message": {"content": secret}}
    out, stats = _scrub_one(json.dumps(src))
    rec = json.loads(out)
    assert set(rec) == {"sessionId", "requestId", MARKER_KEY}
    assert secret not in out
    assert stats["by_type"] == {"<other>": 1}, "a matching type value leaked into the counts"


@pytest.mark.parametrize("value,kept", [
    (2 ** 63 - 1, True), (-(2 ** 63), True), (0, True),
    (2 ** 63, False), (-(2 ** 63) - 1, False), (int("7" * 4000), False),
])
def test_tombstone_keeps_only_index_sized_integers(value, kept):
    """An int chain value is an index. A 4,000-digit one is a data channel."""
    src = {"type": "assistant", "uuid": "u-1", "apiBlockIndex": value,
           "message": {"content": MUST_DROP[0]}}
    rec = json.loads(_scrub_one(json.dumps(src))[0])
    assert ("apiBlockIndex" in rec) is kept
    if kept:
        assert rec["apiBlockIndex"] == value


def test_retire_still_mines_a_session_whose_compact_summary_was_tombstoned(tmp_path, monkeypatch):
    """The consumer, not the shape: `gaius retire` (the cluster CronJob runs it
    over the uploaded copies) must not file a session as compacted because its
    one compact summary was dropped. It decides that in cmd_retire and hands the
    set to _mine_uncompacted_sessions, which skips every compacted stem.
    A clean compact summary in a second session is the control."""
    from gaius import _core, retire

    sessions = tmp_path / "sessions"
    sessions.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path / "home"))        # no ~/.grok, ~/.codex sweep
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(_core, "PROJECT_DIR", sessions)
    monkeypatch.setattr(_core, "STAGING_DIR", tmp_path / "staged")
    monkeypatch.setattr(_core, "EXTRA_SESSIONS_DIR", None)

    def summary(text, uuid):
        return json.dumps({"type": "user", "uuid": uuid, "parentUuid": "u-1",
                           "sessionId": SESSION, "isCompactSummary": True,
                           "isVisibleInTranscriptOnly": True,
                           "timestamp": "2026-10-07T04:12:33.120Z",
                           "message": {"role": "user", "content": text}})

    body = _assistant("clean reasoning", uuid="u-1", parent=None)
    dirty = body + "\n" + summary(f"Summary: the deploy used {MUST_DROP[0]}", "u-2") + "\n"
    clean = body + "\n" + summary("Summary: the deploy failed on a missing binary.", "u-3") + "\n"
    (sessions / "tombstoned.jsonl").write_text(scrub_jsonl(dirty)[0])
    (sessions / "control.jsonl").write_text(clean)

    seen = {}

    def capture(conn, staged, compacted_stems, all_jsonl):
        seen["compacted"] = set(compacted_stems)
        return 0

    monkeypatch.setattr(retire, "_mine_uncompacted_sessions", capture)
    retire.cmd_retire([])
    assert seen["compacted"] == {"control"}


def test_tombstone_is_ascii_and_never_matches():
    for secret in MUST_DROP:
        line = _assistant(f"value {secret} here")
        out, _ = _scrub_one(line)
        assert out.isascii()
        assert has_credential_line(out) is False


def test_tombstone_is_strict_json_even_when_the_record_carried_nan():
    """Python's json accepts NaN; JSON does not. A tombstone must parse anywhere."""
    line = ('{"type":"assistant","uuid":"u-1","apiBlockIndex":NaN,'
            '"message":{"content":"' + MUST_DROP[0] + '"}}')
    out, _ = _scrub_one(line)

    def strict(c):
        raise ValueError(f"non-standard constant {c}")

    rec = json.loads(out, parse_constant=strict)
    assert "apiBlockIndex" not in rec and rec["uuid"] == "u-1"


def test_non_json_matching_line_gets_the_minimal_tombstone():
    secret = MUST_DROP[0]
    out, stats = _scrub_one(f"plain text, no json, {secret}")
    assert json.loads(out) == {MARKER_KEY: MARKER}
    assert stats["by_type"] == {"<non-json>": 1}


def test_non_object_json_matching_line_gets_the_minimal_tombstone():
    secret = MUST_DROP[0]
    out, _ = _scrub_one(json.dumps(["list", secret]))
    assert json.loads(out) == {MARKER_KEY: MARKER}


# ── Line structure ───────────────────────────────────────────────────────────

def test_mixed_file_keeps_line_count_order_and_clean_bytes():
    secret = MUST_DROP[3]
    sha_line = _assistant(MUST_KEEP[3], uuid="u-5", parent="u-4")
    lines = [
        _assistant("first, clean", uuid="u-1", parent=None),
        _assistant(f"second carries {secret}", uuid="u-2", parent="u-1"),
        "",
        f"not json at all {secret}",
        sha_line,
        _tool_result("last, clean, no trailing newline", uuid="u-6", parent="u-5"),
    ]
    text = "\n".join(lines)          # deliberately no trailing newline
    out, stats = scrub_jsonl(text)
    got = out.split("\n")
    assert len(got) == len(lines) and out.count("\n") == text.count("\n")
    for i in (0, 2, 4, 5):
        assert got[i] == lines[i], f"clean line {i} changed"
    for i in (1, 3):
        assert json.loads(got[i])[MARKER_KEY] == MARKER
    assert secret not in out
    assert stats["records"] == 5 and stats["dropped"] == 2


def test_parent_chain_stays_walkable_through_a_tombstone():
    secret = MUST_DROP[4]
    recs = [_assistant("step 1", uuid="u-1", parent=None)]
    for i in range(2, 6):
        body = f"step {i} used {secret}" if i == 3 else f"step {i}"
        recs.append(_assistant(body, uuid=f"u-{i}", parent=f"u-{i - 1}"))
    out, _ = scrub_jsonl("\n".join(recs) + "\n")
    parents = {}
    for ln in out.splitlines():
        rec = json.loads(ln)
        parents[rec["uuid"]] = rec["parentUuid"]
    walk, cur = [], "u-5"
    while cur is not None:
        walk.append(cur)
        cur = parents[cur]
    assert walk == ["u-5", "u-4", "u-3", "u-2", "u-1"]


def test_crlf_line_endings_are_preserved():
    secret = MUST_DROP[0]
    text = _assistant("clean") + "\r\n" + _assistant(f"has {secret}") + "\r\n"
    out, _ = scrub_jsonl(text)
    a, b, tail = out.split("\n")
    assert a == _assistant("clean") + "\r" and b.endswith("\r") and tail == ""
    assert json.loads(b)[MARKER_KEY] == MARKER


def test_u2028_inside_a_record_does_not_split_it():
    line = _assistant("one\u2028two\u2029three")
    assert "\u2028" in line, "fixture: the separator must be raw in the record"
    out, stats = scrub_jsonl(line + "\n")
    assert out == line + "\n" and stats["records"] == 1


def test_bytes_round_trip_keeps_invalid_utf8_byte_identical():
    clean = b'{"type":"user","uuid":"u-1","message":{"content":"caf\xe9 \xff"}}\n'
    dirty = ('{"type":"user","uuid":"u-2","message":{"content":"' + MUST_DROP[0] + ' \xe9"}}\n')
    data = clean + dirty.encode("latin-1")
    out, stats = scrub_jsonl_bytes(data)
    assert out.startswith(clean)
    assert stats["dropped"] == 1
    assert MUST_DROP[0].encode() not in out


# ── transform (the archive path's strip_bloat hook) ──────────────────────────

def test_transform_runs_on_clean_records_only():
    calls = []

    def t(line):
        calls.append(line)
        return line.replace("clean", "CLEAN")

    clean, dirty = _assistant("clean"), _assistant(f"has {MUST_DROP[0]}")
    out, stats = scrub_jsonl(clean + "\n" + dirty + "\n", transform=t)
    a, b, _ = out.split("\n")
    assert a == clean.replace("clean", "CLEAN") and calls == [clean]
    assert json.loads(b)[MARKER_KEY] == MARKER
    assert stats["transformed"] == 1


def test_drop_is_decided_on_the_original_not_the_truncated_record():
    """A truncating transform can cut a token below the matcher's length floor."""
    secret = MUST_DROP[0]
    line = _assistant(f"aaaa {secret} bbbb")

    def truncate(s):
        return s.replace(secret, secret[:8])

    assert not has_credential_line(truncate(line)), "fixture: truncated copy must not match"
    out, _ = scrub_jsonl(line + "\n", transform=truncate)
    assert json.loads(out)[MARKER_KEY] == MARKER


def test_transform_output_that_matches_is_dropped():
    line = _assistant("clean")
    out, _ = scrub_jsonl(line + "\n", transform=lambda s: s.replace("clean", MUST_DROP[0]))
    assert json.loads(out)[MARKER_KEY] == MARKER and MUST_DROP[0] not in out


# ── stats, dry-run CLI ───────────────────────────────────────────────────────

def test_stats_count_records_drops_labels_and_types():
    lines = [_assistant("clean"), _assistant(f"x {MUST_DROP[0]}"),
             _tool_result(f"y {MUST_DROP[6]}")]
    _, stats = scrub_jsonl("\n".join(lines) + "\n")
    assert stats["records"] == 3 and stats["dropped"] == 2
    assert stats["by_type"] == {"assistant": 1, "user": 1}
    assert any(lb.startswith("prefix.00:") for lb in stats["by_label"])
    assert any(lb.startswith("prefix.17:") for lb in stats["by_label"])
    for label in stats["by_label"]:
        assert re.fullmatch(r"(prefix|telemetry)\.\d\d:.+|unlabelled", label)


def test_dry_run_cli_prints_counts_only_and_writes_nothing(tmp_path, capsys):
    secret = MUST_DROP[1]
    a = tmp_path / "proj" / "a.jsonl"
    a.parent.mkdir()
    a.write_text(_assistant("clean") + "\n" + _assistant(f"z {secret}") + "\n")
    b = tmp_path / "proj" / "sub" / "b.jsonl"
    b.parent.mkdir()
    b.write_text(_tool_result("fine") + "\n")
    before = {p: p.read_bytes() for p in (a, b)}
    assert scrub._main(["--dry-run", str(tmp_path)]) == 0
    printed = capsys.readouterr().out
    report = json.loads(printed)
    assert report["files"] == 2 and report["records"] == 3 and report["dropped"] == 1
    assert secret not in printed and secret[4:] not in printed
    assert {p: p.read_bytes() for p in (a, b)} == before


def test_dry_run_cli_walks_like_the_hook_no_symlinks(tmp_path, capsys):
    """The hook ships `find -name '*.jsonl' -type f`: no symlink is followed.

    ~/.claude/projects/<p>/memory is a symlink into the memory repo. Counting
    through it measured files the hook never uploads.
    """
    secret = MUST_DROP[0]
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / "s.jsonl").write_text(_assistant("clean") + "\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.jsonl").write_text(_assistant(f"has {secret}") + "\n")
    (proj / "memory").symlink_to(outside, target_is_directory=True)
    (proj / "linked.jsonl").symlink_to(outside / "x.jsonl")
    assert scrub._main(["--dry-run", str(proj)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["files"] == 1 and report["dropped"] == 0


# ── The hook's canary must agree with the module ─────────────────────────────

HOOK = Path(__file__).resolve().parents[2] / "hooks" / "gaius-scrub-upload"


@pytest.mark.skipif(not HOOK.is_file() or shutil.which("bash") is None,
                    reason="hooks/ not shipped with this package, or no bash")
def test_hook_canary_matches_the_module():
    """The upload hook compares the scrub of its canary to a pinned string.

    If the tombstone format changes here and not there, every upload fails
    closed and silently stops. This keeps the two in step. The hook writes its
    tokens split ('ghp_''...') so no scanner sees one in the file, so the
    assignments are evaluated by bash, exactly as the hook evaluates them. The
    hook feeds the canary to scrub_jsonl_bytes, the function its upload calls,
    so this does too.
    """
    text = HOOK.read_text()
    assigns = [ln for ln in text.splitlines() if re.match(r"^CANARY_[A-Z0-9]+='", ln)]
    assert not any("$(" in ln or "`" in ln for ln in assigns), "canary lines must be plain assignments"
    names = ("CANARY_L1", "CANARY_L2", "CANARY_L3", "CANARY_L4",
             "CANARY_T1", "CANARY_T2", "CANARY_T4")
    script = "\n".join(assigns) + "\nprintf '%s\\n' " + " ".join(f'"${n}"' for n in names) + "\n"
    out = subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True).stdout
    l1, l2, l3, l4, t1, t2, t4 = out.split("\n")[:7]
    assert all((l1, l2, l3, l4, t1, t2, t4)), "a canary assignment is missing from the hook"
    assert "from gaius.scrub import scrub_jsonl_bytes" in text.split("CANARY_RC=")[0], \
        "the canary must run the function the upload calls"
    data = (l1 + "\n" + l2 + "\n" + l3 + "\n" + l4 + "\n").encode()   # bash <<< adds the last newline
    scrubbed, stats = scrub_jsonl_bytes(data)
    assert scrubbed == (t1 + "\n" + t2 + "\n" + l3 + "\n" + t4 + "\n").encode()
    assert extract.RE_SECRET_PREFIX.search(l1), "L1 must carry a prefix-shaped token"
    assert not extract.RE_SECRET_PREFIX.search(l2), "L2 must be telemetry-only"
    assert scrub._parse(l4) is scrub._UNPARSEABLE and not has_credential_line(l4), \
        "L4 must be dropped for not parsing, nothing else"
    assert stats["dropped"] == 3 and stats["unparseable"] == 1
    for ln in assigns:   # the file itself carries no whole token
        assert not any(p.search(ln) for p in scrub.DROP_PATTERNS), "unsplit token in a canary line"


# ── retire.archive_session: the same semantics on the archive path ──────────

def _archive(tmp_path, monkeypatch, content, **kwargs):
    from tests.test_credential_drop import _archive_capture
    return _archive_capture(tmp_path, monkeypatch, content, **kwargs)


def test_archive_session_tombstones_and_keeps_line_count(tmp_path, monkeypatch):
    secret = MUST_DROP[2]
    lines = [_assistant("first, clean", uuid="u-1", parent=None),
             _assistant(f"second carries {secret}", uuid="u-2", parent="u-1"),
             _assistant("third, clean", uuid="u-3", parent="u-2")]
    result, uploaded = _archive(tmp_path, monkeypatch, "\n".join(lines) + "\n")
    assert result is not None
    got = uploaded.split("\n")
    assert len(got) == 4 and got[3] == ""
    assert got[0] == lines[0] and got[2] == lines[2], "clean records were rewritten"
    rec = json.loads(got[1])
    assert rec[MARKER_KEY] == MARKER and rec["uuid"] == "u-2" and rec["parentUuid"] == "u-1"
    assert secret not in uploaded


def test_archive_session_still_strips_clean_records(tmp_path, monkeypatch):
    big = {"type": "tool_result", "content": "x" * 9000, "uuid": "u-7"}
    _, uploaded = _archive(tmp_path, monkeypatch, json.dumps(big) + "\n")
    rec = json.loads(uploaded)
    assert MARKER_KEY not in rec and "[stripped" in rec["content"]


def test_archive_session_drops_a_token_the_strip_would_cut(tmp_path, monkeypatch):
    """strip_bloat keeps the first and last 2048 chars; a token straddling the
    cut leaves only its first 8 chars, below every length floor. The original
    record carried it whole, so the record must not ship."""
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    rec = {"type": "tool_result", "content": "a" * 2040 + secret + "b" * 5000, "uuid": "u-8"}
    from gaius.extract import strip_bloat
    assert not has_credential_line(json.dumps(strip_bloat(rec))), "fixture: cut copy must not match"
    _, uploaded = _archive(tmp_path, monkeypatch, json.dumps(rec) + "\n")
    assert json.loads(uploaded)[MARKER_KEY] == MARKER
    assert secret[:8] not in uploaded


def test_archive_session_without_strip_ships_clean_bytes_untouched(tmp_path, monkeypatch):
    big = json.dumps({"type": "tool_result", "content": "x" * 9000, "uuid": "u-9"},
                     separators=(",", ":"))
    _, uploaded = _archive(tmp_path, monkeypatch, big + "\n", strip_before_archive=False)
    assert uploaded == big + "\n"
