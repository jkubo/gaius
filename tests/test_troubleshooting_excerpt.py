"""`troubleshooting/` files must be excerpted to their marked lines, not head-cut.

This tier is the largest in the corpus by a wide margin — measured 2026-08-29 over
the live memory dir: median ~1474 tokens, p90 ~4195, max ~20668, with 155 of 176
files over 800 tokens. The budget pool they draw on is ~1625 tokens at the budgets
both inject hooks actually pass, so injected whole roughly 88% of the tier cannot
fit even a completely EMPTY pool. `Domain` had a head-truncation rule and `Feedback`
a rule-extraction rule; `Troubleshooting` had none and competed full-body against
tiers self-limiting to ~200 tokens.

Head-truncation is the wrong cut for THIS tier specifically: these files open with
RCA narrative and put the gotcha and the fix further down, so the first 800 chars
reliably keep the story and drop the answer. The authoring convention is the lever
instead — 162 of 176 files mark the load-bearing lines with 🔴/⛔/🔑/⚠️.
"""
import pytest

from gaius import _core
from gaius import facts as gfacts
from gaius import landscape as L
from gaius.landscape import _troubleshooting_excerpt

PAD = "narrative filler that carries no marker and should not survive. " * 40


def test_marked_lines_survive_and_unmarked_narrative_does_not():
    body = (
        "# A gotcha with a long backstory\n\n"
        + PAD
        + "\n🔴 `_alive()` fails OPEN — a `-f` match catches the poller's own shell.\n"
        + PAD
        + "\n⛔ Never `pkill -f` for this; use `-x`.\n"
    )
    out = _troubleshooting_excerpt(body)
    assert "# A gotcha with a long backstory" in out   # title orients the reader
    assert "_alive()` fails OPEN" in out
    assert "Never `pkill -f` for this" in out
    assert "narrative filler" not in out
    assert len(out) < len(body) / 4                    # the point of the exercise


def test_a_marked_heading_pulls_the_paragraph_beneath_it():
    """The payload of `## 🔑 ...` is the text BELOW it, never the heading itself.

    Without this the extract degrades into a table of contents — every marked
    heading kept, every insight under it dropped. That failure is silent: the
    entry still injects, still looks on-topic, and says nothing.
    """
    body = (
        "# Title\n\n" + PAD + "\n"
        "## 🔑 The load-bearing insight\n"
        "\n"
        "A liveness scheme that requires the dead party to file its own death\n"
        "certificate cannot report a kill.\n"
        "\n"
        + PAD
    )
    out = _troubleshooting_excerpt(body)
    assert "## 🔑 The load-bearing insight" in out
    assert "cannot report a kill" in out, (
        "a marked heading was kept without its paragraph — the extract is a "
        "table of contents, not the insight"
    )
    assert "narrative filler" not in out


def test_variation_selector_form_of_the_warning_sign_is_matched():
    """⚠️ is U+26A0 + VS16. Matching the base codepoint must catch both forms."""
    with_vs = "# T\n\n" + PAD + "\n⚠️ the presentation-selected form\n"
    bare = "# T\n\n" + PAD + "\n⚠ the bare form\n"
    assert "presentation-selected form" in _troubleshooting_excerpt(with_vs)
    assert "bare form" in _troubleshooting_excerpt(bare)


def test_unmarked_file_falls_back_to_head_truncation():
    """14 of 176 files carry no marker. They must degrade, never disappear."""
    body = "# Plain file\n\n" + PAD
    out = _troubleshooting_excerpt(body)
    assert "# Plain file" in out
    assert "truncated" in out
    assert "excerpted to marked lines" not in out
    assert len(out) < 1000


def test_short_files_are_returned_by_the_caller_untouched():
    """Bodies under the 800-char gate never reach this function; if one does, it
    still must not be mangled into a fallback that hides its own content."""
    body = "# Short\n\n🔴 the whole point\n"
    out = _troubleshooting_excerpt(body)
    assert "the whole point" in out


def test_the_char_cap_is_enforced():
    """A file that is nothing BUT markers must still not blow the pool."""
    body = "# T\n\n" + "".join(f"🔴 marked line number {i}\n" for i in range(400))
    out = _troubleshooting_excerpt(body, max_chars=500)
    assert len(out) < 700          # cap + the trailing notice
    assert "marked line number 0" in out


def test_it_reports_which_cut_it_made():
    """The reader must be able to tell an excerpt from a truncation, because the
    two imply different follow-ups: 'read the file for the rest of the story'
    versus 'the marked lines ARE the story'."""
    marked = "# T\n\n" + PAD + "\n🔑 keep me\n"
    plain = "# T\n\n" + PAD
    assert "excerpted to marked lines" in _troubleshooting_excerpt(marked)
    assert "truncated" in _troubleshooting_excerpt(plain)


# --------------------------------------------------------------------------
# The integration case. The unit tests above characterise a NEW function, so
# they cannot fail on the pre-fix baseline — there was nothing to call. This one
# can: it reproduces the actual production shape, where a typical-sized
# troubleshooting file is simply too large for the pool it draws on.
# --------------------------------------------------------------------------

TERM = "zorbulax"


def _fm(name, body, desc="a note under test"):
    # description must not carry TERM — see test_memory_pool_best_first for why
    # stamping it on fillers collapses IDF and selects nothing.
    return f"---\nname: {name}\ndescription: \"{desc}\"\n---\n\n{body}\n"


@pytest.fixture
def memory_dir(tmp_path, monkeypatch):
    for d in ("feedback", "domain", "troubleshooting", "project"):
        (tmp_path / d).mkdir()
    for i in range(30):
        (tmp_path / "project" / f"filler-{i:02d}.md").write_text(
            _fm(f"filler-{i:02d}", "unrelated content, never the query term."))

    # A file of ordinary size for this tier: ~4000 tokens, against a domain pool
    # of 0.65 * 2500 = 1625. Median in the live corpus is ~1474 and p90 ~4195,
    # so this is not a pathological case — it is the middle of the distribution.
    # BM25 divides by document length, so a term mentioned three times in a
    # 2700-word file scores ~1.1 and never clears the `> 3.0` keyword floor —
    # it would be dropped at SCORING and the test would prove nothing about the
    # budget. Real files of this size are about their term throughout, so the
    # narrative mentions it throughout too.
    big = (
        f"# {TERM} gotcha with a long backstory\n\n"
        + (f"RCA narrative about {TERM} that opens the file, no marker. " * 260)
        + f"\n\n## 🔑 The load-bearing insight\n\n"
        + f"The {TERM} latch is written only by the party that just died.\n\n"
        + (f"more {TERM} narrative that should not be injected. " * 60)
        + f"\n🔴 never poll {TERM} with a substring match; it fails OPEN.\n"
    )
    (tmp_path / "troubleshooting" / "big-gotcha.md").write_text(
        _fm("big-gotcha", big))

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


def test_a_typical_sized_troubleshooting_file_fits_the_production_pool(memory_dir, capsys):
    """The regression: at the budget the hooks actually pass, this must inject.

    Measured 2026-08-29 before the fix: 155 of 176 live troubleshooting files
    exceeded 800 tokens against a 1625-token pool, so ~88% of the tier could not
    fit even an EMPTY pool. The tier was configured, scored, and unreachable.

    If this fails, troubleshooting is being injected whole again and the tier has
    silently priced itself out of production budgets.
    """
    L.cmd_inject(["--budget", "2500", "--skills-budget", "0", "--no-always-skills",
                  "--no-semantic", "--format", "plain", "--task", TERM])
    out = capsys.readouterr().out
    assert "Troubleshooting: big-gotcha" in out, (
        "a ~4000-token troubleshooting file did not fit the 1625-token pool — "
        "check that _troubleshooting_excerpt is still wired into cmd_inject"
    )
    # And it must have kept the load-bearing lines, not just any 800 chars.
    assert "written only by the party that just died" in out
    assert "it fails OPEN" in out
    assert "RCA narrative that opens the file" not in out
