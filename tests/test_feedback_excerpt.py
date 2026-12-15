"""The feedback excerpt rule must bound guidance, never inflate, never cut the rule.

The rule this replaces assumed a layout — `<rule> **Why:** … **How to apply:** …` —
that a measurable slice of the live corpus does not follow, and for those files it
made the entry LARGER than the file it was excerpting. Measured 2026-08-29 over 186
live feedback files: 8 inflated, worst case 685 -> 1150 tokens.

Two shapes cause it, and both reduce to the same mistake — `rule_text` was taken as
everything before `**Why:**`, which can already contain the `**How to apply:**`
section that is then appended to it a second time:

  * `**How to apply:**` occurring BEFORE `**Why:**`  (2 files)
  * no `**Why:**` anywhere in the file             (6 files)

Separately the How section terminated only on `\\n##`, `\\n**When` or `\\n---`, and
most files contain none of them, so it ran to end-of-file. That is what priced the
tier out of production: feedback_delegate_to_grok_by_default injected 774 tokens —
a 77-token rule plus 692 tokens of unterminated guidance — taking 60% of the global
remainder and blocking seven other feedback rules from its own pool.
"""
import pytest

from gaius import _core
from gaius import facts as gfacts
from gaius import landscape as L
from gaius.landscape import _feedback_excerpt

RULE = "Always re-probe live state before claiming a thing is deployed."
GUIDE = "step after step of guidance that just keeps going and going. " * 60
WHY = "because a stale status line reads exactly like a fresh one. " * 20


def test_how_before_why_does_not_duplicate_the_how_section():
    """The 2-file shape. Taking text before `**Why:**` swept up the How section,
    which was then appended again — 685 -> 1150 tokens of the same content."""
    body = f"{RULE}\n\n**How to apply:** do the probe.\n\n**Why:** {WHY}"
    out = _feedback_excerpt(body)
    assert out.count("do the probe.") == 1, "the How section was emitted twice"
    assert len(out) < len(body)


def test_missing_why_does_not_duplicate_the_body():
    """The 6-file shape. With no `**Why:**`, rule_text became the WHOLE body."""
    body = f"{RULE}\n\n**How to apply:** do the probe."
    out = _feedback_excerpt(body)
    assert out.count("do the probe.") == 1
    assert out.count(RULE) == 1


@pytest.mark.parametrize("body", [
    f"{RULE}\n\n**How to apply:** x.\n\n**Why:** {WHY}",          # how before why
    f"{RULE}\n\n**How to apply:** x.",                            # no why
    f"{RULE}\n\n**Why:** {WHY}\n\n**How to apply:** x.",          # the ordered case
    f"{RULE}\n\nplain prose with neither marker. " * 30,          # no how at all
])
def test_the_excerpt_is_never_larger_than_the_file(body):
    """The invariant the old rule violated 8 times. An excerpter that can inflate
    is worse than none: it spends MORE budget the less well-formed the file is."""
    assert len(_feedback_excerpt(body)) <= len(body)


def test_an_unterminated_how_section_is_capped():
    """No `\\n##` / `\\n**When` / `\\n---` present, so it used to run to EOF."""
    body = f"{RULE}\n\n**Why:** short.\n\n**How to apply:** {GUIDE}"
    out = _feedback_excerpt(body, how_cap=400)
    assert len(out) < len(body) / 2
    assert RULE in out


def test_the_rule_itself_is_never_truncated():
    """⚠️ The caps bound GUIDANCE only. A feedback entry is a hard rule whose
    operative clause is the statement at the top — cutting that drops the gate."""
    long_rule = "NEVER do the dangerous thing under any circumstance. " * 12
    body = f"{long_rule}\n\n**Why:** short.\n\n**How to apply:** {GUIDE}"
    out = _feedback_excerpt(body, how_cap=100, total_cap=100_000)
    assert long_rule.strip() in out, "the operative rule text was cut"


def test_a_file_with_no_how_section_is_still_capped():
    """9 live files have no `**How to apply:**`. They bypassed excerpting entirely
    and injected full-body — including feedback/INDEX.md at 3624 tokens."""
    body = "a very long feedback note with no structural markers at all. " * 200
    out = _feedback_excerpt(body, total_cap=800)
    assert len(out) < 1000
    assert "truncated" in out


def test_a_well_formed_file_keeps_both_parts():
    """The common case must be untouched — median over the live corpus moved
    212 -> 210 tokens, which is the point: this bounds the tail, not the body."""
    body = f"{RULE}\n\n**Why:** {WHY}\n\n**How to apply:** do the probe first."
    out = _feedback_excerpt(body)
    assert RULE in out
    assert "do the probe first." in out
    assert "stale status line" not in out, "the Why narrative should be dropped"


# --------------------------------------------------------------------------
# Integration: the production symptom. One unterminated feedback file must not
# consume the pool and shut out every other rule.
# --------------------------------------------------------------------------

TERM = "zorbulax"


def _fm(name, body, desc="a note under test"):
    return f"---\nname: {name}\ndescription: \"{desc}\"\n---\n\n{body}\n"


@pytest.fixture
def memory_dir(tmp_path, monkeypatch):
    for d in ("feedback", "domain", "troubleshooting", "project"):
        (tmp_path / d).mkdir()
    for i in range(30):
        (tmp_path / "project" / f"filler-{i:02d}.md").write_text(
            _fm(f"filler-{i:02d}", "unrelated content, never the query term."))

    # A hog with an unterminated How section: a short rule, then guidance that
    # runs to EOF. Under the old rule this injected the lot and spent the pool.
    hog = (f"{TERM} rule one: always re-probe.\n\n"
           f"**Why:** {TERM} because status lies.\n\n"
           f"**How to apply:** " + (f"{TERM} guidance that never terminates. " * 90))
    (tmp_path / "feedback" / "hog.md").write_text(_fm("hog", hog))

    # A second rule that must still get a slot. Its size is the experiment, so
    # it is stated rather than guessed. The feedback pool at budget 2500 is
    # 0.40 * 2500 = 1000 tokens, and under the OLD rule the hog above yields
    # ~860, so a token-sized second rule would have fit alongside it even
    # unfixed and the test would assert something the bug never violated. At
    # ~215 tokens: 860 + 215 > 1000 (dropped when unfixed) while the hog's
    # post-fix ~310 leaves 310 + 215 well inside the pool.
    small = (f"{TERM} rule two: verify the artifact.\n\n"
             f"**Why:** {TERM} short.\n\n"
             f"**How to apply:** " + (f"{TERM} check the artifact itself. " * 26))
    (tmp_path / "feedback" / "small.md").write_text(_fm("small", small))

    monkeypatch.setattr(L, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(L, "INJECT_MIN_PRIORITY", 0.0)
    conn = _core.init_db(tmp_path / "facts.db")
    gfacts.upsert_fact(conn, "networking", "seed", f"{TERM} corpus seed",
                       "operator", "s1", "test")
    conn.commit()
    conn.close()
    return tmp_path


def test_one_unbounded_rule_does_not_shut_out_the_others(memory_dir, capsys):
    """The regression. Before the fix the hog took the pool on its own.

    Live analogue, measured 2026-08-29: feedback_delegate_to_grok_by_default
    injected 774 tokens against a 1000-token pool and seven other matching
    feedback rules were dropped behind it. After the fix it injects 435 and three
    rules fit where one did.
    """
    L.cmd_inject(["--budget", "2500", "--skills-budget", "0", "--no-always-skills",
                  "--no-semantic", "--format", "plain", "--task", TERM])
    out = capsys.readouterr().out
    # Fixture guard: if the hog itself were dropped the pool would be empty and
    # `small` would inject even unfixed — a test that cannot fail.
    assert "Feedback: hog" in out, "the high scorer must still be injected"
    assert "Feedback: small" in out, (
        "a second feedback rule was shut out by the first — check that the How "
        "section is still capped in _feedback_excerpt"
    )
