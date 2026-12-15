"""RE_SECRET_PREFIX run guards: the same matches, in linear time.

The terraform and basic-auth URL alternatives open on a character class, and
each scanned the whole letter/digit run at every position of it: 100k
characters of `a-` took ~4 s (the URL scheme alone) and of `a` ~15 s (both).
extract._TERRAFORM_START and extract._URL_SCHEME_START skip only positions
where the alternative would already have matched earlier in the same search.

Both halves are pinned here. The guarded pattern finds exactly what the
unguarded one finds, spans and groups, through finditer, so every restart after
a match is exercised; and the adversarial runs finish far inside a second. The
unguarded pattern is the guarded one with the guards cut out, so a new
alternative is checked against the guards without touching this file.

Every credential-shaped sample is generated at run time from the pattern
itself; no literal in this file reads as a credential.
"""
import random
import re
import time
from re import _constants as C, _parser as sre_parse

import pytest

from gaius import extract, scrub
from tests.test_credential_drop import MUST_DROP, MUST_KEEP, SK_CASES

GUARDS = (extract._TERRAFORM_START, extract._URL_SCHEME_START, "(?=sk-)")


def _unguarded():
    src = extract.RE_SECRET_PREFIX.pattern
    for guard in GUARDS:
        assert src.count(guard) == 1, f"guard not found exactly once: {guard[:24]}"
        src = src.replace(guard, "")
    return re.compile(src)


UNGUARDED = _unguarded()


def _matches(pattern, text):
    return [(m.span(), m.groups()) for m in pattern.finditer(text)]


# ── a sampler: one random string per alternative, tails at or near minimum ───

_ALPHABET = [chr(c) for c in range(32, 127)] + ["\n", "\t"]
_CATEGORY = {
    C.CATEGORY_SPACE: str.isspace,
    C.CATEGORY_NOT_SPACE: lambda ch: not ch.isspace(),
    C.CATEGORY_DIGIT: str.isdigit,
    C.CATEGORY_WORD: lambda ch: ch.isalnum() or ch == "_",
}


def _in_class(items, ch):
    o, negate, hit = ord(ch), False, False
    for op, arg in items:
        if op is C.NEGATE:
            negate = True
        elif op is C.LITERAL:
            hit = hit or o == arg
        elif op is C.RANGE:
            hit = hit or arg[0] <= o <= arg[1]
        elif op is C.CATEGORY:
            hit = hit or _CATEGORY[arg](ch)
    return hit != negate


def _sample(tree, rng, members):
    out = []
    for op, arg in tree:
        if op is C.LITERAL:
            out.append(chr(arg))
        elif op is C.IN:
            if id(arg) not in members:
                members[id(arg)] = [ch for ch in _ALPHABET if _in_class(arg, ch)]
            out.append(rng.choice(members[id(arg)]))
        elif op in (C.MAX_REPEAT, C.MIN_REPEAT):
            lo, hi, sub = arg
            out.extend(_sample(sub, rng, members) for _ in range(rng.randint(lo, min(hi, lo + 4))))
        elif op is C.SUBPATTERN:
            out.append(_sample(arg[-1], rng, members))
        elif op is C.BRANCH:
            out.append(_sample(rng.choice(arg[1]), rng, members))
        elif op not in (C.AT, C.ASSERT, C.ASSERT_NOT):   # assertions match no text
            raise AssertionError(f"extend the sampler for {op}")
    return "".join(out)


_SHAPES = [sre_parse.parse(p.pattern) for p in scrub._top_level_alternatives(UNGUARDED)]
_GLUE = ["-", "_", ".", "+", "~", "/", "=", " ", "\n", "\\n", "\\t", "%2F", "%20",
         "\x1b[0m", "\x1b[K", "\\u00a0", '"', "'", ":", "@", "://", "PRIVATE KEY", "task-"]
_RUNS = ["abcdefghijklmnopqrstuvwxyz", "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", "0123456789abcdef",
         "0123456789", "+.-0123456789", "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-"]


def _corpus(seed, n):
    """Samples of every alternative glued to runs, short `0-9+.-` gaps, URL tails
    and escapes: the places a guard could wrongly skip a match."""
    rng, members = random.Random(seed), {}

    def piece():
        r = rng.random()
        if r < 0.35:
            return _sample(rng.choice(_SHAPES), rng, members)
        if r < 0.55:
            chars = rng.choice(_RUNS)
            return "".join(rng.choice(chars) for _ in range(rng.choice([1, 2, 3, 9, 14, 15, 16, 20, 40])))
        if r < 0.70:
            return "".join(rng.choice("0123456789+.-") for _ in range(rng.randint(1, 3)))
        if r < 0.80:
            return rng.choice("abxyAB") + rng.choice(["", "1", "-b", "+c"]) + "://" + "u" + ":" + "p" + "@"
        return rng.choice(_GLUE)

    return ["".join(piece() for _ in range(rng.randint(1, 8))) for _ in range(n)]


@pytest.fixture(scope="module")
def corpus():
    return _corpus(seed=20261013, n=40_000)


# ── same matches ─────────────────────────────────────────────────────────────

def test_guards_are_the_only_difference():
    """Cutting the three guards out leaves a pattern with every alternative."""
    assert len(scrub._top_level_alternatives(UNGUARDED)) == len(
        scrub._top_level_alternatives(extract.RE_SECRET_PREFIX))
    assert UNGUARDED.groups == extract.RE_SECRET_PREFIX.groups


def test_same_matches_on_the_credential_fixtures():
    fixtures = MUST_DROP + MUST_KEEP + SK_CASES
    diffs = [i for i, text in enumerate(fixtures)
             if _matches(extract.RE_SECRET_PREFIX, text) != _matches(UNGUARDED, text)]
    assert not diffs, f"fixtures {diffs} match differently"


def test_same_matches_on_a_generated_corpus(corpus):
    assert sum(1 for s in corpus if UNGUARDED.search(s)) > len(corpus) // 2, "corpus barely matches"
    diffs = [s for s in corpus if _matches(extract.RE_SECRET_PREFIX, s) != _matches(UNGUARDED, s)]
    assert not diffs, f"{len(diffs)} differ, first: {diffs[0]!r}"


def test_the_corpus_can_see_a_wrong_guard(corpus):
    """A guard that only lets runs START (the obvious fix) misses matches that
    begin where a previous one ended; this corpus has to catch that."""
    naive = re.compile(UNGUARDED.pattern
                       .replace(r"|[A-Za-z0-9]{14,}", r"|(?<![A-Za-z0-9])[A-Za-z0-9]{14,}")
                       .replace(r"|[a-zA-Z][a-zA-Z0-9+.-]*://", r"|(?<![a-zA-Z0-9+.-])[a-zA-Z][a-zA-Z0-9+.-]*://"))
    assert naive.pattern != UNGUARDED.pattern
    assert any(_matches(naive, s) != _matches(UNGUARDED, s) for s in corpus)


# ── linear time ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("unit", ["a-", "a", "A1", "abc.def.", "0123456789abcdef", "a12"])
def test_long_runs_stay_linear(unit):
    """100k characters each; the unguarded pattern takes 4 to 15 s on these."""
    text = (unit * (100_000 // len(unit) + 1))[:100_000]
    best = min(_timed(text) for _ in range(2))
    assert best < 1.0, f"{unit!r} run took {best:.2f}s"


def _timed(text):
    start = time.perf_counter()
    for _ in extract.RE_SECRET_PREFIX.finditer(text):
        pass
    return time.perf_counter() - start


def test_scrub_labels_skip_the_guards():
    """A lookaround matches no text, so it must not leak into a scrub label."""
    hints = [scrub._hint(p.pattern) for p in scrub._top_level_alternatives(extract.RE_SECRET_PREFIX)]
    assert ".atlasv1." in hints and "://:@" in hints and "sk-" in hints
    assert sum("AKIA" in h for h in hints) == 1, "a guard's literals named another alternative"


def test_boolean_prefilter_matches_full_redaction_predicates(corpus):
    """Keep the fast yes/no decision equivalent to scanning all alternatives."""
    import json
    nested = json.dumps({"value": json.dumps({"data": "\n" + "sk-" + "T" * 32})})
    distant = ("a" * 100_000) + " " + nested
    fixtures = [nested, distant] + [
        name + sep + "ACCEſS" + sep + "KEY=" + "T" * 24
        for name in ("ſecret", "SECRET") for sep in ("", "_", "-")
    ]
    for text in fixtures:
        assert extract.has_credential(text)
    for text in fixtures + MUST_DROP + MUST_KEEP + SK_CASES + corpus:
        expected = bool(extract.RE_SECRET_PREFIX.search(text)
                        or extract.RE_AWS_SECRET_ACCESS_KEY.search(text)
                        or any(p in text for p in extract.GEMINI_CREDENTIAL_PATTERNS))
        assert extract.has_credential(text) == expected
