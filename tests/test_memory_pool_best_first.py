"""Tiers sharing the domain budget pool must be spent BEST-FIRST, not in table order.

`_MEMORY_DIRS` declares `domain` one row above `troubleshooting`, and the selection
loop used to spend the shared 65% pool to exhaustion one tier at a time. Because
both tiers use an identical cosine threshold (0.40) and an identical score formula,
their scores are directly comparable and nothing marks either as the higher
priority — so declaration order alone decided who got the pool.

Measured live 2026-08-29 on the task "tessera phantom running executor pgrep alive
false positive": `Domain:search` (score 3.09) and `Domain:security` (2.24) were
injected while `Troubleshooting:tessera-phantom-running-is-four-bugs` (18.29) was
dropped for want of the 435 tokens they had just spent. A noise-level match beat an
on-point one by 6x, purely on row order.

The two tests below are deliberately a matched pair. One alone would not
distinguish "sorted by score" from "table reordered to put troubleshooting first" —
so the second makes DOMAIN the stronger match and requires it to win. A fix that
merely swapped the rows passes the first and fails the second.
"""
import pytest

from gaius import _core
from gaius import facts as gfacts
from gaius import landscape as L

# A term in no real memory file, so IDF stays high and both fixtures clear the
# `> 3.0` keyword floor that applies when semantic scoring is off.
TERM = "zorbulax"
BUDGET = 4000   # ample: this test is about ORDER, not about survival


def _write(path, name, text, desc="a note under test"):
    # The description must NOT mention TERM by default: `search_text` is
    # name + description + body, so a term stamped on every filler lands in every
    # document, drives df to the corpus size, and collapses IDF below the keyword
    # floor — selecting nothing and passing no assertion for the right reason.
    path.write_text(f"---\nname: {name}\ndescription: \"{desc}\"\n---\n\n{text}\n")


def _strong(term=TERM):
    """High BM25: many occurrences in a short document."""
    return f"{term} " * 40


def _weak(term=TERM):
    """Lower BM25: few occurrences diluted across a long document."""
    return (f"{term} " * 3) + ("unrelated padding words " * 40)


@pytest.fixture
def memory_dir(tmp_path, monkeypatch):
    for d in ("feedback", "domain", "troubleshooting", "project"):
        (tmp_path / d).mkdir()

    # IDF is log((total_docs + 1) / (df + 1) + 0.5). With only the two files under
    # test, idf collapses and BOTH fall under the keyword floor — the block would
    # select nothing and the test would pass for the wrong reason.
    for i in range(30):
        _write(tmp_path / "project" / f"filler-{i:02d}.md", f"filler-{i:02d}",
               "unrelated content that never mentions the query term.")

    monkeypatch.setattr(L, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.setattr(L, "INJECT_MIN_PRIORITY", 0.0)

    # cmd_inject returns early — before the memory block — on an empty corpus
    # ("No corpus entries available.") and again on one that clears no threshold.
    # Seed one matching fact purely to reach the block under test.
    conn = _core.init_db(tmp_path / "facts.db")
    gfacts.upsert_fact(conn, "networking", "seed-fact",
                       f"{TERM} is the scratch corpus seed", "operator", "s1", "test")
    conn.commit()
    conn.close()
    return tmp_path


def _inject(capsys):
    L.cmd_inject(["--budget", str(BUDGET), "--skills-budget", "0",
                  "--no-always-skills", "--no-semantic", "--format", "plain",
                  "--task", TERM])
    return capsys.readouterr().out


def _order(out):
    """Positions of the two entries in the rendered output, which preserves
    injection order."""
    return out.index("Troubleshooting: ts-note"), out.index("Domain: dom-note")


def test_higher_scoring_troubleshooting_is_spent_before_domain(memory_dir, capsys):
    """The regression. Before the fix, `domain` took the pool on row order alone."""
    _write(memory_dir / "domain" / "dom-note.md", "dom-note", _weak())
    _write(memory_dir / "troubleshooting" / "ts-note.md", "ts-note", _strong())

    out = _inject(capsys)
    assert "Troubleshooting: ts-note" in out and "Domain: dom-note" in out, (
        "both must be injected at this budget — if one is missing the test has "
        "become about survival, not order"
    )
    ts_at, dom_at = _order(out)
    assert ts_at < dom_at, (
        "the higher-scoring troubleshooting entry was spent after a weaker domain "
        "entry — the shared pool is back on _MEMORY_DIRS declaration order"
    )


def test_higher_scoring_domain_is_still_spent_first(memory_dir, capsys):
    """The matched half: swapping which tier matches better must swap the order.

    This is what makes the pair meaningful. A 'fix' that just moved
    `troubleshooting` above `domain` in `_MEMORY_DIRS` would satisfy the test
    above and fail this one — it would have replaced one fixed order with another
    fixed order rather than sorting by score.
    """
    _write(memory_dir / "domain" / "dom-note.md", "dom-note", _strong())
    _write(memory_dir / "troubleshooting" / "ts-note.md", "ts-note", _weak())

    out = _inject(capsys)
    assert "Troubleshooting: ts-note" in out and "Domain: dom-note" in out
    ts_at, dom_at = _order(out)
    assert dom_at < ts_at, (
        "domain scored higher here and must be spent first — ordering is by "
        "score, not by tier identity"
    )
