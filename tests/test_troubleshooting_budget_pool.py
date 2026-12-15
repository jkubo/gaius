"""`troubleshooting/` must draw on the DOMAIN budget pool, not the feedback one.

The tier was added to `_MEMORY_DIRS` (subdir, label, max_items, cosine) but not to
the budget taxonomy below it, where the pool is chosen by

    is_domain_type = (type_label == "Domain")

"Troubleshooting" is not "Domain", so it fell to the `else` branch and competed for
the 40% feedback pool. Two things make that pool unwinnable for it: `feedback`
iterates FIRST in `_MEMORY_DIRS`, and its hard gates are exempt from the count cap,
so the pool is routinely spent before a troubleshooting file is ever costed — every
candidate then hits `continue` and is dropped silently.

The symptom is the nastiest kind: the tier is configured, its files are on disk and
score fine, and the feature still returns nothing. Measured live 2026-08-29 on the
query "phantom tesserae statusline revoked blast radius" — 0 troubleshooting entries
at budget 12000, 2 at budget 40000, with the feedback count identical (1) at both.
It was starvation, never a ranking loss. Both inject hooks run budgets in the low
thousands, so in production the tier could not surface at all.

This test reproduces that shape directly: one feedback file sized to nearly exhaust
the 40% pool, one small troubleshooting file matching the same query. Under the bug
the troubleshooting file is dropped; under the fix it is paid for from the 65% pool.
"""
import pytest

from gaius import _core
from gaius import facts as gfacts
from gaius import landscape as L

# A term that appears in no real memory file, so IDF stays high and both fixtures
# clear the `kw_score > 1.0` emit gate on keyword scoring alone.
TERM = "zorbulax"

BUDGET = 2000          # -> feedback pool 800 tokens, domain pool 1300
FEEDBACK_TOKENS = 700  # sized to sit just UNDER the feedback cap on its own


@pytest.fixture
def memory_dir(tmp_path, monkeypatch):
    """A scratch memory tree holding exactly two competing files."""
    for d in ("feedback", "troubleshooting", "project"):
        (tmp_path / d).mkdir()

    # IDF is log((total_docs + 1) / (df + 1) + 0.5). With only the two files under
    # test, total_docs=2 and df=2 give idf≈0.4, which drops BOTH below the
    # `kw_score > 1.0` emit gate — the block would select nothing and the test
    # would pass or fail for the wrong reason. Populate the corpus so IDF is
    # realistic and the gate under test is the BUDGET one.
    for i in range(30):
        (tmp_path / "project" / f"filler-{i:02d}.md").write_text(
            f"---\nname: filler-{i:02d}\ndescription: \"unrelated\"\n---\n\n"
            "unrelated content that never mentions the query term.\n"
        )

    # The sizes are the whole experiment, so they are stated rather than guessed
    # (estimate_tokens is ~chars/4, and "zorbulax " is 9 chars):
    #   feedback    ~675 tokens -> fits the 800 pool alone, and SPENDS it
    #   troublesh.  ~150 tokens -> 675 + 150 > 800, so under the bug it is dropped
    # If the feedback file were oversized it would be dropped itself, the pool
    # would stay empty, and the troubleshooting file would inject even unfixed —
    # a test that cannot fail. test_feedback_alone_* below guards exactly that.
    bulk = f"{TERM} " * 300
    (tmp_path / "feedback" / "bulky-rule.md").write_text(
        f"---\nname: bulky-rule\ndescription: \"a {TERM} rule\"\n---\n\n{bulk}\n"
    )
    (tmp_path / "troubleshooting" / "target-gotcha.md").write_text(
        f"---\nname: target-gotcha\ndescription: \"a {TERM} gotcha\"\n---\n\n"
        + f"{TERM} appears here too. " * 24 + "\n"
    )

    monkeypatch.setattr(L, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    # The per-session dedup would otherwise suppress on the maintainer's ambient id.
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    # This test isolates the memory-file budget block. Corpus-fact ranking has its
    # own floor and a single fresh scratch fact does not clear it, which would trip
    # the "No entries meet scoring threshold" return before the block under test.
    monkeypatch.setattr(L, "INJECT_MIN_PRIORITY", 0.0)

    # cmd_inject returns at `if not entries:` — printing "No corpus entries
    # available." — BEFORE the memory-file block ever runs. An empty scratch DB
    # therefore makes every assertion below vacuously fail, so seed one unrelated
    # fact. There is a SECOND early return right after it ("No entries meet
    # scoring threshold for injection."), so the seed must also match the task —
    # it is here to reach the memory block, not to compete for its budget, which
    # is a separate pool that corpus facts draw from only after memory files.
    conn = _core.init_db(tmp_path / "facts.db")
    gfacts.upsert_fact(conn, "networking", "seed-fact",
                       f"{TERM} is the scratch corpus seed for this test",
                       "operator", "s1", "test")
    conn.commit()
    conn.close()
    return tmp_path


def _inject(capsys):
    L.cmd_inject(["--budget", str(BUDGET), "--skills-budget", "0",
                  "--no-always-skills", "--no-semantic", "--format", "plain",
                  "--task", TERM])
    return capsys.readouterr().out


def test_feedback_alone_does_not_exhaust_the_domain_pool(memory_dir, capsys):
    """Guards the fixture: the feedback file must actually be injected."""
    assert "bulky-rule" in _inject(capsys)


def test_troubleshooting_survives_a_spent_feedback_pool(memory_dir, capsys):
    """The regression. Before the fix this asserted-absent file was dropped.

    If this fails, `is_domain_type` has stopped counting "Troubleshooting" and the
    tier is starving again — silently, which is exactly why it needs a test.
    """
    out = _inject(capsys)
    assert "target-gotcha" in out, (
        "troubleshooting/ was dropped while feedback held the pool — "
        "check `is_domain_type` in cmd_inject's budget-cap block"
    )


def test_troubleshooting_is_labelled_as_its_own_tier(memory_dir, capsys):
    """Sharing domain's POOL must not mean losing its own section label."""
    assert "Troubleshooting: target-gotcha" in _inject(capsys)
