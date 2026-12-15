"""RE_AWS_SECRET_ACCESS_KEY flag branch: the same redactions, in linear time.

The `--` flag branch opened at every `--` and scanned the rest of the `[\\w-]`
run from each one: 20k characters of `-` took ~27 s, of `--a` ~10 s.
extract._FLAG_RUN_START opens it only at the start of a run and walks to that
run's first `--`. A match can now start earlier than it did, so this file pins
what callers see rather than spans: the text telemetry's redaction writes, where
each match and its group 1 end, and whether has_credential() fires.

The unguarded pattern is the guarded one with the guard swapped back for a bare
`--`, so a later edit to the pattern is checked without touching this file.
Every credential-shaped sample is assembled at run time; no literal in this
file reads as a credential.
"""
import random
import re
import time

import pytest

from gaius import extract
from tests.test_credential_drop import MUST_DROP, MUST_KEEP

GUARDED = extract.RE_AWS_SECRET_ACCESS_KEY
_REDACTED = "[REDACTED]"


def _unguarded():
    src = GUARDED.pattern
    guard = extract._FLAG_RUN_START + "--"
    assert src.count(guard) == 1, "guard not found exactly once"
    return re.compile(src.replace(guard, "--"))


UNGUARDED = _unguarded()


def _redact(pattern, text):
    """telemetry.redact_args's replacement for this pattern, verbatim."""
    return pattern.sub(
        lambda m: (m.group(1) + "=" + _REDACTED) if (m.lastindex or 0) >= 1 else _REDACTED,
        text,
    )


def _seen(pattern, text):
    """Everything a caller can observe: the redacted text, each match's end and
    group-1 end, and the has_credential() verdict."""
    return (_redact(pattern, text),
            [(m.end(), m.end(1)) for m in pattern.finditer(text)],
            bool(pattern.search(text)))


# ── a generated corpus: names with values, glued and spaced, plus noise ──────

_NAMES = ["secret_access_key", "SECRET_ACCESS_KEY", "AWS_SECRET_ACCESS_KEY", "secretAccessKey",
          "secret-access-key", "minio_secret_access_key", "secretaccesskey", "aws-secret-access-key"]
_LEADS = ["", "--", "--aws-", "---", "a--", "a--b--", "--x--", "set ", "set a.", "set a.b.", "set\t",
          "x-", "_", "-", "set --"]
_SEPS = ["=", " = ", ": ", ":", " ", "  ", '"=', '\\"=', '":"', '\\":\\"', '="', "='", " -", "\t", ""]
_NOISE = ["-", "--", "a", "x", "set", " ", "\t", ".", "_", "=", ":", '"', "'", "\\", "é", "1", ",",
          ";", "&", "\n", _REDACTED, "foo.", "--x"]


def _value(rng):
    return rng.choice([
        "".join(rng.choice("abcdefXYZ0123") for _ in range(rng.randint(3, 12))),
        _REDACTED + "x", "abcdef\\", "a b c d e f", "-abcdefg", "x\\\\\\", "é" * 8, "abcdef--g",
    ])


def _corpus(seed, n):
    rng = random.Random(seed)
    out = []
    for _ in range(n):
        parts = []
        for _ in range(rng.randint(1, 5)):
            if rng.random() < 0.5:
                parts.append(rng.choice(_LEADS) + rng.choice(_NAMES) + rng.choice(_SEPS) + _value(rng))
            else:
                parts.append("".join(rng.choice(_NOISE) for _ in range(rng.randint(1, 6))))
        out.append("".join(parts))
    return out


@pytest.fixture(scope="module")
def corpus():
    return _corpus(seed=20261013, n=40_000)


# ── same redactions ──────────────────────────────────────────────────────────

def test_the_guard_is_the_only_difference():
    assert UNGUARDED.pattern != GUARDED.pattern
    assert UNGUARDED.groups == GUARDED.groups


def test_same_redactions_on_the_credential_fixtures():
    fixtures = MUST_DROP + MUST_KEEP
    assert sum(1 for t in fixtures if UNGUARDED.search(t)) >= 7, "the AWS fixtures moved"
    diffs = [i for i, t in enumerate(fixtures) if _seen(GUARDED, t) != _seen(UNGUARDED, t)]
    assert not diffs, f"fixtures {diffs} redact differently"


def test_same_redactions_on_a_generated_corpus(corpus):
    assert sum(1 for s in corpus if UNGUARDED.search(s)) > len(corpus) // 3, "corpus barely matches"
    diffs = [s for s in corpus if _seen(GUARDED, s) != _seen(UNGUARDED, s)]
    assert not diffs, f"{len(diffs)} differ, first: {diffs[0]!r}"


def test_the_corpus_can_see_a_wrong_guard(corpus):
    """Opening only at a `--` no `[\\w-]` precedes (the obvious fix) misses a flag
    glued to a word, `a--aws-secret-access-key VALUE`; this corpus has to catch it."""
    naive = re.compile(UNGUARDED.pattern.replace("|--", r"|(?<![\w-])--", 1))
    assert naive.pattern != UNGUARDED.pattern
    assert any(_seen(naive, s) != _seen(UNGUARDED, s) for s in corpus)


# ── linear time ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("unit", ["-", "--", "--a", "a--b", "--secret", "-secret-access-"])
def test_long_runs_stay_linear(unit):
    """100k characters each; the unguarded pattern takes 2 to 27 s on 20k of these."""
    text = (unit * (100_000 // len(unit) + 1))[:100_000]
    best = min(_timed(text) for _ in range(2))
    assert best < 1.0, f"{unit!r} run took {best:.2f}s"


def _timed(text):
    start = time.perf_counter()
    for _ in GUARDED.finditer(text):
        pass
    _redact(GUARDED, text)
    return time.perf_counter() - start
