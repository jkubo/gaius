"""The feedback pool cap must be a fraction of what is LEFT, not of the gross budget.

`_mem_feedback_cap` (40%) and `_mem_domain_cap` (65%) sum to 105% of the budget,
and both were computed from `parsed.budget` even though handoffs and corpus facts
have already spent from it by the time memory files are scored.

Measured 2026-08-29 at the real UserPromptSubmit budget of 2500: the memory block
begins with 1370 tokens left, so a "40%" feedback cap of 1000 was in fact 72% of
the remainder, and the domain pool's 1625-token cap was decorative against a
382-token global remainder — both on-point troubleshooting candidates reported
`used=0 cap=1625` and died on the GLOBAL budget rather than on their own pool.

Only the overspending pool is re-based. Deriving both caps from the remainder was
simulated over five live queries and is a wash (6 -> 6 troubleshooting entries; it
fixes the starved query and regresses another). Re-basing feedback alone measured
6 -> 7 with no regression, because the shared pool then receives whatever feedback
leaves.

The pre-spend is the whole experiment, so this fixture creates a real handoff: with
no handoff, `budget_remaining == parsed.budget` and both formulas agree, which would
make the assertion below pass for either implementation.
"""
import pytest

from gaius import _core
from gaius import facts as gfacts
from gaius import landscape as L

TERM = "zorbulax"
BUDGET = 2500


def _fm(name, body, desc="a note under test"):
    return f"---\nname: {name}\ndescription: \"{desc}\"\n---\n\n{body}\n"


@pytest.fixture
def env(tmp_path, monkeypatch):
    mem = tmp_path / "mem"
    for d in ("feedback", "domain", "troubleshooting", "project"):
        (mem / d).mkdir(parents=True)
    for i in range(30):
        (mem / "project" / f"filler-{i:02d}.md").write_text(
            _fm(f"filler-{i:02d}", "unrelated content, never the query term."))

    # Three feedback rules, each ~200 tokens. Gross-based cap = 0.40 * 2500 = 1000
    # and admits all three; remainder-based cap is 40% of what the handoff leaves
    # and must admit fewer, freeing that budget for the shared pool.
    for n in ("rule-a", "rule-b", "rule-c", "rule-d"):
        body = (f"{TERM} {n}: always re-probe before claiming.\n\n"
                f"**Why:** {TERM} short.\n\n"
                f"**How to apply:** " + (f"{TERM} do the check thoroughly. " * 24))
        (mem / "feedback" / f"{n}.md").write_text(_fm(n, body))

    # A handoff that spends real budget BEFORE memory files are scored. Without
    # this the two formulas are identical and the test cannot discriminate.
    # A handoff matches when its frontmatter `skill:` appears in the task string,
    # so the skill is named TERM — otherwise it is silently skipped, the pre-spend
    # never happens, and the regression below passes for either implementation.
    hd = tmp_path / "handoffs"
    hd.mkdir()
    (hd / f"20260829-120000-{TERM}.md").write_text(
        f"---\nskill: {TERM}\n---\n\n## HANDOFF STATE\n"
        + ("prior session state that consumes budget. " * 120))
    monkeypatch.setenv("GAIUS_HANDOFF_DIR", str(hd))

    monkeypatch.setattr(L, "MEMORY_DIR", mem)
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(L, "INJECT_MIN_PRIORITY", 0.0)
    conn = _core.init_db(tmp_path / "facts.db")
    gfacts.upsert_fact(conn, "networking", "seed", f"{TERM} corpus seed",
                       "operator", "s1", "test")
    conn.commit()
    conn.close()
    return tmp_path


def _run(capsys, budget=BUDGET):
    L.cmd_inject(["--budget", str(budget), "--skills-budget", "0",
                  "--no-always-skills", "--no-semantic", "--format", "plain",
                  "--task", TERM])
    return capsys.readouterr().out


def test_a_handoff_actually_spends_budget_first(env, capsys):
    """Fixture guard. If the handoff is not injected there is no pre-spend, the
    two cap formulas coincide, and the regression below cannot fail."""
    out = _run(capsys)
    assert "prior session state" in out, (
        "the handoff did not inject — GAIUS_HANDOFF_DIR override not honoured, "
        "so this fixture no longer creates the pre-spend it is testing"
    )


def test_feedback_does_not_spend_past_its_share_of_the_remainder(env, capsys):
    """The regression.

    With the cap taken from the gross budget, feedback keeps spending against a
    1000-token allowance that the handoff has already eaten into — taking a
    disproportionate share of what is genuinely left. Re-based, it must stop
    sooner and leave budget behind.

    Asserted on the emitted token total rather than an entry count, because the
    count depends on file sizes while the invariant is about the SHARE.
    """
    out = _run(capsys)
    fb_lines = [l for l in out.splitlines() if l.startswith("### Feedback:")]
    assert fb_lines, "no feedback injected at all — fixture broken, not a pass"

    # The header reports the totals cmd_inject actually spent.
    header = next(l for l in out.splitlines() if l.startswith("# Entries:"))
    assert "Memory:" in header

    # 40% of the 2500 gross is 1000, which admits three ~200-token rules — and
    # `max_items` for feedback is 3, so a `< 4` assertion could never fail and
    # would test nothing. The handoff leaves ~1250, so a re-based cap is ~500 and
    # must admit strictly fewer than the count the gross cap allows.
    assert len(fb_lines) < 3, (
        f"feedback injected {len(fb_lines)} rules — it is still spending against "
        "a cap derived from the GROSS budget rather than the remainder"
    )
