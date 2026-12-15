"""recent-roll test suite — the ## Recent State auto-roll safety gate.

Pure-function / tmp_path only; no facts.db, no live MEMORY_DIR.

The gate was REDESIGNED 2026-07-28 (mnemos #123). It is now a single safety
property — PROVABLE REDUNDANCY — expressed in five fail-closed steps:

  (1) an explicit ``📌`` / ``<!--pin-->`` pin → KEEP (⚠️ is NO LONGER a veto)
      unless ``ignore_pins=True`` (operator override; homing + INDEX still gate),
  (2) no trailing pointer (``→ <file>`` / ``[label](path)``) → KEEP,
  (3) ``home_text_provider is None`` → KEEP — "cannot verify ⇒ keep", the
      INVERSE of the old contract where omitting it skipped the check,
  (4) otherwise evict iff the pointer target genuinely contains the bullet's
      signature (``MIN_HOME_HITS`` = 2 tokens, ``HOME_MATCH_FRACTION`` = 0.5),
  (5) ``index_reach_provider`` (wired by ``roll_recent_state``) → KEEP if any
      INDEX_TREE target is unlisted. ``None`` skips (homing-only unit tests).

Age, the done-marker and the per-bullet date NO LONGER GATE ANYTHING;
``section_date`` / ``max_age_days`` are accepted for call-site compatibility and
deliberately not consulted. The retired behaviours are asserted RETIRED below
(``test_*_no_longer_blocks_when_homed``) so a silent revert fails the suite.

The helper predicates (``_has_trailing_pointer``, ``_has_done_marker``,
``_bullet_date``, ``_section_date``) still exist and are still tested —
``_section_date`` in particular still drives the archive filename.
"""
import datetime as dt
from pathlib import Path

import pytest

from gaius.recentstate import (
    MIN_HOME_HITS,
    INDEX_TREES,
    _LISTED_LEFT,
    should_evict,
    roll_recent_state,
    cmd_recent_roll,
    index_lists,
    _targets_index_reachable,
    _has_trailing_pointer,
    _has_done_marker,
    _has_veto,
    _has_pin,
    pin_removals,
    _bullet_date,
    _section_date,
)

SEC = dt.date(2026, 7, 20)   # section header date; passed through, never consulted

# The canonical roll-off bullet: a trailing pointer plus two unmistakable
# code-span/compound signature tokens, so the 2-hit homing floor is comfortably met.
EVICTABLE = "- **A**: `drbd-socket-guard` armed on `flannel-mtu`. → project/a.md"
EVICTABLE_SIG = ("drbd-socket-guard", "flannel-mtu")


# ── fixture helpers ──────────────────────────────────────────────────────────

def _homed(*tokens):
    """A ``home_text_provider`` returning a (lowercased) home whose text contains
    ``tokens`` — i.e. the pointer target really absorbed the fact."""
    body = ("# home\n\n" + " ".join(tokens) + "\n").lower()
    return lambda _text: body


def _unrelated(_text):
    """A home_text_provider whose target EXISTS but shares no signature."""
    return "# home\n\nunrelated notes about pvc provisioning and volumes.\n"


def _write_home(root, rel, *tokens):
    """Write the pointer-target file under ``root`` (== MEMORY.md's parent) with
    content carrying the bullet's signature tokens, so the real roll can resolve
    and verify it. The relative path itself is included because it is a signature
    token too (``project/a.md`` is a compound identifier)."""
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("# home\n\n" + " ".join(tokens) + "\n" + rel + "\n", encoding="utf-8")
    return p


def _write_unrelated_home(root, rel):
    """Write the pointer target with content that does NOT contain the signature."""
    p = Path(root) / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text("# home\n\nUnrelated notes about storage volumes and PVC provisioning.\n",
                 encoding="utf-8")
    return p


# ─────────────────────────────────────────────────────────────────────────────
# The gate, step by step
# ─────────────────────────────────────────────────────────────────────────────

class TestShouldEvictGate:
    def test_homed_pointered_bullet_evicts(self):
        assert should_evict(EVICTABLE, SEC, 7,
                            home_text_provider=_homed(*EVICTABLE_SIG)) is True

    def test_no_pointer_keeps(self):
        # homed, but NO trailing pointer (no durable home named) → KEEP
        b = "- **E**: `drbd-socket-guard` and `flannel-mtu` rewritten, no home left."
        assert should_evict(b, SEC, 7,
                            home_text_provider=_homed(*EVICTABLE_SIG)) is False

    def test_no_home_text_provider_keeps(self):
        """⚠️ THE INVERTED CONTRACT. ``home_text_provider=None`` used to mean
        "skip the homing check" (evict on the proxies alone); it now means
        "cannot verify ⇒ KEEP". A caller that omits it must evict NOTHING."""
        assert should_evict(EVICTABLE, SEC, 7) is False
        assert should_evict(EVICTABLE, SEC, 7, home_text_provider=None) is False

    def test_pointer_target_without_signature_keeps(self):
        # the home file exists and is readable, but does not contain the fact → KEEP
        assert should_evict(EVICTABLE, SEC, 7, home_text_provider=_unrelated) is False

    def test_empty_home_text_keeps(self):
        # target resolved to nothing (missing/unreadable file) → KEEP
        assert should_evict(EVICTABLE, SEC, 7, home_text_provider=lambda _t: "") is False

    def test_pin_mark_keeps_even_when_homed(self):
        b = "- **F**: 📌 `drbd-socket-guard` pins `flannel-mtu`. → project/f.md"
        assert should_evict(b, SEC, 7, home_text_provider=_homed(*EVICTABLE_SIG)) is False
        # sanity: drop the pin and the very same bullet evicts (pin is the only blocker)
        assert should_evict(b.replace("📌 ", ""), SEC, 7,
                            home_text_provider=_homed(*EVICTABLE_SIG)) is True

    def test_html_comment_pin_keeps_even_when_homed(self):
        b = "- **F**: <!--pin--> `drbd-socket-guard` pins `flannel-mtu`. → project/f.md"
        assert should_evict(b, SEC, 7, home_text_provider=_homed(*EVICTABLE_SIG)) is False

    def test_ignore_pins_evicts_homed_pinned_bullet(self):
        b = "- **F**: 📌 `drbd-socket-guard` pins `flannel-mtu`. → project/f.md"
        assert should_evict(b, SEC, 7, home_text_provider=_homed(*EVICTABLE_SIG),
                            ignore_pins=True) is True

    def test_ignore_pins_still_keeps_unhomed(self):
        # override only skips the glyph; a pinned bullet with no home stays
        b = "- **F**: 📌 `drbd-socket-guard` pins `flannel-mtu`. → project/f.md"
        assert should_evict(b, SEC, 7, home_text_provider=_unrelated,
                            ignore_pins=True) is False
        assert should_evict(b, SEC, 7, home_text_provider=None,
                            ignore_pins=True) is False

    def test_ignore_pins_default_false(self):
        b = "- **F**: 📌 `drbd-socket-guard` pins `flannel-mtu`. → project/f.md"
        assert should_evict(b, SEC, 7, home_text_provider=_homed(*EVICTABLE_SIG)) is False

    def test_markdown_link_pointer_evicts(self):
        b = "- **H**: `dirty-clone` covers `kernel-lsm` now [see](project/h.md)"
        assert should_evict(b, SEC, 7,
                            home_text_provider=_homed("dirty-clone", "kernel-lsm",
                                                      "project/h.md")) is True

    def test_inline_transformation_arrow_is_not_a_pointer(self):
        # "A→B" mid-bullet names no home file → KEEP even though fully homed
        b = "- **G**: migrated `linstor-drbd`→tailscale, `flannel-mtu` retuned."
        assert should_evict(b, SEC, 7,
                            home_text_provider=_homed("linstor-drbd", "flannel-mtu")) is False


# ─────────────────────────────────────────────────────────────────────────────
# Retired semantics — these MUST NOT come back. Each of these bullets was KEPT
# by the old gate and is deliberately EVICTED by the new one.
# ─────────────────────────────────────────────────────────────────────────────

class TestRetiredGateConditions:
    def test_veto_mark_no_longer_blocks_when_homed(self):
        """⚠️ was the old veto. It is ambient on nearly every Recent-State bullet,
        which is precisely why the roll evicted nothing for weeks. Only 📌 pins now."""
        b = "- **F**: ⚠️ `drbd-socket-guard` armed on `flannel-mtu`. → project/f.md"
        assert _has_veto(b)                                    # the glyph IS still there
        assert should_evict(b, SEC, 7,
                            home_text_provider=_homed(*EVICTABLE_SIG)) is True

    def test_missing_done_marker_no_longer_blocks_when_homed(self):
        """No ✅ / LIVE / RESOLVED / MERGED anywhere, and no date-stamp either —
        the old gate KEPT this; homing is the only ground truth now."""
        b = "- **D**: `drbd-socket-guard` bound to `flannel-mtu`. → project/d.md"
        assert not _has_done_marker(b)
        assert _bullet_date(b, SEC) is None
        assert should_evict(b, SEC, 7,
                            home_text_provider=_homed(*EVICTABLE_SIG)) is True

    def test_recent_bullet_no_longer_blocked_by_age(self):
        # dated the same day as the header (age 0) — the old gate needed age > 7
        b = "- **B** (2026-07-20): `drbd-socket-guard` on `flannel-mtu`. → project/b.md"
        assert should_evict(b, SEC, 7,
                            home_text_provider=_homed(*EVICTABLE_SIG, "2026-07-20")) is True

    def test_missing_section_date_no_longer_blocks(self):
        # section_date=None used to be an automatic KEEP; it is no longer consulted
        assert should_evict(EVICTABLE, None, 7,
                            home_text_provider=_homed(*EVICTABLE_SIG)) is True

    def test_max_age_days_is_not_consulted(self):
        # any max_age_days gives the same verdict — the kwarg is call-site compat only
        prov = _homed(*EVICTABLE_SIG)
        assert should_evict(EVICTABLE, SEC, 0, home_text_provider=prov) is True
        assert should_evict(EVICTABLE, SEC, 99999, home_text_provider=prov) is True


# ─────────────────────────────────────────────────────────────────────────────
# MIN_HOME_HITS = 2 — one shared token is too weak to authorise a delete
# ─────────────────────────────────────────────────────────────────────────────

class TestHomeHitFloor:
    def test_floor_is_two(self):
        assert MIN_HOME_HITS == 2

    def test_single_signature_hit_keeps(self):
        # sig = {alpha-widget, project/x.md}; home carries only ONE of them.
        # fraction = 1/2 = 0.5 PASSES HOME_MATCH_FRACTION, so this isolates the
        # raised hit floor: 1 hit < MIN_HOME_HITS → KEEP.
        b = "- **X**: `alpha-widget` rolled out. → project/x.md"
        assert should_evict(b, SEC, 7, home_text_provider=_homed("alpha-widget")) is False

    def test_second_signature_hit_flips_to_evict(self):
        b = "- **X**: `alpha-widget` rolled out. → project/x.md"
        assert should_evict(b, SEC, 7,
                            home_text_provider=_homed("alpha-widget",
                                                      "project/x.md")) is True


# ─────────────────────────────────────────────────────────────────────────────
# helper predicates (still exported, still used — _section_date names the archive)
# ─────────────────────────────────────────────────────────────────────────────

class TestPredicates:
    def test_trailing_arrow_pointer(self):
        assert _has_trailing_pointer("text → project/x.md")
        assert _has_trailing_pointer("text → `gotchas.md`")
        assert _has_trailing_pointer("text → archive + project/x.md")
        assert _has_trailing_pointer("text → CLAUDE.md.")

    def test_trailing_markdown_link(self):
        assert _has_trailing_pointer("text [cd](project/cd.md)")
        assert _has_trailing_pointer("text → [seo](project/seo.md), [rev](project/rev.md)")

    def test_middot_separated_targets(self):
        # Gap 93: the index's own house separator. Two live bullets ended this way and
        # read as pointer-less, so recent-roll could never take them.
        assert _has_trailing_pointer(
            "text → `project/a.md` · `troubleshooting/b.md`")
        assert _has_trailing_pointer("text → project/a.md · troubleshooting/b.md")

    def test_inline_arrow_is_not_trailing_pointer(self):
        assert not _has_trailing_pointer("migrated LINSTOR→tailscale, done.")
        assert not _has_trailing_pointer("OLLAMA_URL→no svc; all escalate GChat.")

    def test_no_pointer_at_all(self):
        assert not _has_trailing_pointer("just a plain sentence with no home.")

    def test_done_markers(self):
        assert _has_done_marker("shipped ✅ today")
        for tok in ("LIVE", "FIXED", "RESOLVED", "MERGED", "DONE", "SHIPPED"):
            assert _has_done_marker(f"status {tok} now")
        assert not _has_done_marker("live state of the system")   # lowercase prose

    def test_veto_detects_warning_glyph(self):
        # the predicate still exists (and still detects); it just no longer GATES.
        assert _has_veto("something ⚠️ careful")
        assert _has_veto("something ⚠ careful")   # bare glyph, no VS16
        assert not _has_veto("no warning here")

    def test_pin_detects_only_explicit_markers(self):
        assert _has_pin("hold this 📌")
        assert _has_pin("hold this <!--pin-->")
        assert not _has_pin("something ⚠️ careful")   # ambient warning is NOT a pin
        assert not _has_pin("nothing special here")

    def test_section_date_parse(self):
        assert _section_date(["## Recent State (2026-07-20)"]) == dt.date(2026, 7, 20)
        assert _section_date(["no header here"]) is None

    def test_full_date_year_used_directly(self):
        assert _bullet_date("thing (2026-05-01) old", SEC) == dt.date(2026, 5, 1)

    def test_short_date_infers_section_year(self):
        assert _bullet_date("thing (07-01) old", SEC) == dt.date(2026, 7, 1)

    def test_newest_stamp_governs(self):
        # a bullet with an old ref but touched recently is governed by the newest
        assert _bullet_date("from (07-01) updated (07-19)", SEC) == dt.date(2026, 7, 19)

    def test_dec_jan_boundary_infers_prior_year(self):
        jan = dt.date(2026, 1, 5)
        # bullet month (12) > header month (1) → prior year
        assert _bullet_date("thing (12-20) shipped", jan) == dt.date(2025, 12, 20)


# ─────────────────────────────────────────────────────────────────────────────
# end-to-end roll: verbatim archive landing + MEMORY.md mutation
# ─────────────────────────────────────────────────────────────────────────────

def _doc(*recent_bullets):
    return (
        "# MEMORY\n\n"
        "## Project Files\n\n- **P**: [x](project/p.md) terse index line\n\n"
        "## Recent State (2026-07-20)\n\n" + "\n".join(recent_bullets) + "\n"
    )


class TestRollEndToEnd:
    # one evictable bullet + one KEEP per surviving fail-closed step
    KEEP_NO_POINTER = "- **D**: `etcd-quota` raised to 2GiB, no home left."
    KEEP_PINNED = "- **E**: 📌 `drbd-socket-guard` and `flannel-mtu` pinned. → project/e.md"
    KEEP_UNHOMED = "- **C**: `loki-compactor` stalled on `seaweedfs-s3`. → project/c.md"
    KEEP_MISSING_HOME = "- **B**: `mullvad-exit` flapped on `apex-vm`. → project/missing.md"

    def _bullets(self):
        return [EVICTABLE, self.KEEP_MISSING_HOME, self.KEEP_UNHOMED,
                self.KEEP_NO_POINTER, self.KEEP_PINNED]

    def _seed(self, tmp_path, *bullets):
        """Write MEMORY.md plus the home files the bullets point at."""
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc(*(bullets or self._bullets())))
        _write_home(tmp_path, "project/a.md", *EVICTABLE_SIG)
        _write_home(tmp_path, "project/e.md", *EVICTABLE_SIG)   # homed, but PINNED
        _write_unrelated_home(tmp_path, "project/c.md")          # exists, no signature
        return mem

    def test_only_evictable_bullet_removed(self, tmp_path):
        mem = self._seed(tmp_path)
        res = roll_recent_state(mem, tmp_path / "archive", max_age_days=7)
        assert len(res["evicted"]) == 1

        after = mem.read_text()
        assert "**A**" not in after                 # evicted bullet gone
        for keep in ("**B**", "**C**", "**D**", "**E**", "## Project Files"):
            assert keep in after                    # everything else survived

    def test_evicted_line_lands_verbatim(self, tmp_path):
        mem = self._seed(tmp_path)
        res = roll_recent_state(mem, tmp_path / "archive", max_age_days=7)
        arch_text = res["archive_path"].read_text()
        assert res["archive_path"].name == "recent-state-2026-07.md"
        # the evicted line is present byte-for-byte (verbatim, incl. trailing \n)
        assert res["evicted"][0] in arch_text
        assert res["evicted"][0].rstrip("\n") == EVICTABLE

    def test_archive_appends_across_runs(self, tmp_path):
        arch = tmp_path / "archive"
        _write_home(tmp_path, "project/a.md", *EVICTABLE_SIG)
        _write_home(tmp_path, "project/z.md", "zeta-rollout", "kube-proxy")
        m1 = tmp_path / "M1.md"
        m1.write_text(_doc(EVICTABLE))
        roll_recent_state(m1, arch, max_age_days=7)
        m2 = tmp_path / "M2.md"
        other = "- **Z**: `zeta-rollout` swapped `kube-proxy`. → project/z.md"
        m2.write_text(_doc(other))
        res2 = roll_recent_state(m2, arch, max_age_days=7)
        arch_text = res2["archive_path"].read_text()
        assert EVICTABLE in arch_text and other in arch_text   # both runs accreted

    def test_archive_bucket_named_by_section_header_month(self, tmp_path):
        # _section_date still drives the archive filename (independent of any date
        # inside the bullet, which the gate no longer reads at all).
        mem = tmp_path / "MEMORY.md"
        mem.write_text("# MEMORY\n\n## Recent State (2026-01-05)\n\n" + EVICTABLE + "\n")
        _write_home(tmp_path, "project/a.md", *EVICTABLE_SIG)
        res = roll_recent_state(mem, tmp_path / "archive", max_age_days=7)
        assert len(res["evicted"]) == 1
        assert res["archive_path"].name == "recent-state-2026-01.md"

    def test_nothing_evictable_leaves_files_untouched(self, tmp_path):
        mem = self._seed(tmp_path, self.KEEP_MISSING_HOME, self.KEEP_UNHOMED,
                         self.KEEP_NO_POINTER, self.KEEP_PINNED)
        content = mem.read_text()
        res = roll_recent_state(mem, tmp_path / "archive", max_age_days=7)
        assert res["evicted"] == []
        assert mem.read_text() == content               # byte-identical, no rewrite
        assert not res["archive_path"].exists()         # archive not created

    def test_verify_homing_false_evicts_nothing(self, tmp_path):
        """verify_homing=False passes home_text_provider=None → fail-closed KEEP.
        The default is now True (was False), so the plain call above DOES roll."""
        mem = self._seed(tmp_path, EVICTABLE)
        content = mem.read_text()
        res = roll_recent_state(mem, tmp_path / "archive", max_age_days=7,
                                verify_homing=False)
        assert res["evicted"] == []
        assert mem.read_text() == content


class TestIgnorePinsRoll:
    """--ignore-pins is an operator override for ambient 📌 drift. Default
    remains fail-closed; the flag only skips _has_pin, not homing."""

    def test_default_roll_keeps_pinned_even_when_homed(self, tmp_path):
        mem = tmp_path / "MEMORY.md"
        pinned = TestRollEndToEnd.KEEP_PINNED
        mem.write_text(_doc(pinned))
        _write_home(tmp_path, "project/e.md", *EVICTABLE_SIG)
        content = mem.read_text()
        res = roll_recent_state(tmp_path / "MEMORY.md", tmp_path / "archive")
        assert res["evicted"] == []
        assert mem.read_text() == content

    def test_ignore_pins_evicts_homed_pinned(self, tmp_path):
        mem = tmp_path / "MEMORY.md"
        pinned = TestRollEndToEnd.KEEP_PINNED
        mem.write_text(_doc(EVICTABLE, pinned))
        _write_home(tmp_path, "project/a.md", *EVICTABLE_SIG)
        _write_home(tmp_path, "project/e.md", *EVICTABLE_SIG)
        res = roll_recent_state(mem, tmp_path / "archive", ignore_pins=True)
        texts = [ln.rstrip("\n") for ln in res["evicted"]]
        assert EVICTABLE in texts
        assert pinned in texts
        after = mem.read_text()
        assert "**A**" not in after
        assert "**E**" not in after

    def test_ignore_pins_does_not_evict_unhomed(self, tmp_path):
        mem = tmp_path / "MEMORY.md"
        unhomed = TestRollEndToEnd.KEEP_UNHOMED
        mem.write_text(_doc(unhomed))
        _write_unrelated_home(tmp_path, "project/c.md")
        content = mem.read_text()
        res = roll_recent_state(mem, tmp_path / "archive", ignore_pins=True)
        assert res["evicted"] == []
        assert mem.read_text() == content


class TestCliMessage:
    def test_empty_result_does_not_claim_age_or_done_marker(self, tmp_path, capsys):
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc("- **B**: `mullvad-exit` flapped. → project/missing.md"))
        rc = cmd_recent_roll(["--dry-run", "--memory-file", str(mem),
                              "--archive-dir", str(tmp_path / "archive")])
        assert rc == 0
        out = capsys.readouterr().out
        assert "nothing to evict" in out
        assert "aged" not in out
        assert "done-marker" not in out
        assert "--ignore-pins" in out

    def test_ignore_pins_flag_reaches_roll(self, tmp_path, capsys):
        mem = tmp_path / "MEMORY.md"
        pinned = TestRollEndToEnd.KEEP_PINNED
        mem.write_text(_doc(pinned))
        _write_home(tmp_path, "project/e.md", *EVICTABLE_SIG)
        content = mem.read_text()
        rc = cmd_recent_roll(["--dry-run", "--ignore-pins",
                              "--memory-file", str(mem),
                              "--archive-dir", str(tmp_path / "archive")])
        assert rc == 0
        out = capsys.readouterr().out
        assert "would evict 1" in out
        assert mem.read_text() == content   # dry-run: no write

    def test_all_pinned_and_no_section_print_differently(self, tmp_path, capsys):
        """The two empty-result cases must not share one byte-identical sentence.

        'scanned N bullets, all pinned' used to print the same line as
        'scanned nothing because no dated section matched'. Fail if they still do.
        """
        arch = str(tmp_path / "archive")

        no_section = tmp_path / "no-section.md"
        no_section.write_text(
            "# MEMORY\n\n## Project Files\n\n- **P**: [x](project/p.md) no dated section\n"
        )
        rc = cmd_recent_roll(["--dry-run", "--memory-file", str(no_section),
                              "--archive-dir", arch])
        assert rc == 0
        none_out = capsys.readouterr().out

        all_pinned = tmp_path / "all-pinned.md"
        all_pinned.write_text(_doc(
            "- **E**: 📌 `drbd-socket-guard` pinned. → project/e.md",
            "- **F**: 📌 `flannel-mtu` pinned. → project/f.md",
        ))
        rc = cmd_recent_roll(["--dry-run", "--memory-file", str(all_pinned),
                              "--archive-dir", arch])
        assert rc == 0
        pinned_out = capsys.readouterr().out

        assert none_out != pinned_out
        assert none_out == (
            "[recent-roll] nothing to evict — no homed, pointered bullet "
            "survived the gate (📌 veto still on; pass --ignore-pins to override).\n"
        )
        assert "scanned 2 bullet(s)" in pinned_out
        assert "2 pinned" in pinned_out

        census = roll_recent_state(all_pinned, tmp_path / "archive", dry_run=True)
        assert census["scanned_count"] == 2
        assert census["pinned_count"] == 2
        assert census["evicted"] == []
        empty = roll_recent_state(no_section, tmp_path / "archive", dry_run=True)
        assert empty["scanned_count"] == 0
        assert empty["pinned_count"] == 0


class TestDryRun:
    def test_dry_run_mutates_nothing(self, tmp_path):
        mem = tmp_path / "MEMORY.md"
        content = _doc(EVICTABLE, "- **B**: `mullvad-exit` flapped. → project/missing.md")
        mem.write_text(content)
        _write_home(tmp_path, "project/a.md", *EVICTABLE_SIG)
        arch = tmp_path / "archive"
        res = roll_recent_state(mem, arch, max_age_days=7, dry_run=True)
        assert len(res["evicted"]) == 1                 # reports what WOULD go
        assert mem.read_text() == content               # but MEMORY.md untouched
        assert not arch.exists()                        # and no archive written


class TestAtomicReread:
    def test_reads_file_fresh_each_call(self, tmp_path):
        # a peer append between two rolls must be seen by the second run
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc("- **B**: `mullvad-exit` flapped. → project/missing.md"))
        _write_home(tmp_path, "project/a.md", *EVICTABLE_SIG)
        r1 = roll_recent_state(mem, tmp_path / "archive", max_age_days=7)
        assert r1["evicted"] == []
        # a live peer appends an evictable bullet to the section
        text = mem.read_text().rstrip("\n") + "\n" + EVICTABLE + "\n"
        mem.write_text(text)
        r2 = roll_recent_state(mem, tmp_path / "archive", max_age_days=7)
        assert len(r2["evicted"]) == 1                  # re-read caught the append


class TestConcurrencyGuard:
    """The optimistic-concurrency guard: if MEMORY.md changes between the
    start-of-run snapshot and the write, the roll must BAIL — write nothing,
    clobber no peer append. Simulated deterministically via the ``_probe`` seam."""

    def _seed(self, tmp_path):
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc(EVICTABLE,
                            "- **B**: `mullvad-exit` flapped. → project/missing.md"))
        _write_home(tmp_path, "project/a.md", *EVICTABLE_SIG)
        return mem

    def test_concurrent_append_bails_and_preserves(self, tmp_path):
        mem = self._seed(tmp_path)
        arch = tmp_path / "archive"
        peer_line = "- **PEER**: landed mid-roll. → project/peer.md\n"

        def peer_append(p):
            # a live peer appends to MEMORY.md after our snapshot, before our write
            p.write_text(p.read_text().rstrip("\n") + "\n" + peer_line)

        res = roll_recent_state(mem, arch, max_age_days=7, _probe=peer_append)

        assert res["skipped_concurrent"] is True          # guard tripped
        assert peer_line.strip() in mem.read_text()        # peer's fact SURVIVES
        assert EVICTABLE in mem.read_text()                # nothing was evicted
        assert not arch.exists()                           # archive NOT written (no dup)

    def test_probe_noop_writes_normally(self, tmp_path):
        # guard passes when the file is unchanged under it → normal eviction
        mem = self._seed(tmp_path)
        arch = tmp_path / "archive"
        res = roll_recent_state(mem, arch, max_age_days=7, _probe=lambda p: None)
        assert res["skipped_concurrent"] is False
        assert len(res["evicted"]) == 1
        assert EVICTABLE not in mem.read_text()            # evicted out of MEMORY.md
        assert EVICTABLE in res["archive_path"].read_text()

    def test_default_has_skipped_flag_false(self, tmp_path):
        # the normal no-probe path reports the flag and never trips it
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc(EVICTABLE))
        _write_home(tmp_path, "project/a.md", *EVICTABLE_SIG)
        res = roll_recent_state(mem, tmp_path / "archive", max_age_days=7)
        assert res["skipped_concurrent"] is False
        assert len(res["evicted"]) == 1


# ─────────────────────────────────────────────────────────────────────────────
# homing-verification guard, exercised through the real file-resolution path
# (_pointer_target_paths → _resolve_home_text). Conservative: unverifiable → KEEP.
# ─────────────────────────────────────────────────────────────────────────────

class TestHomingGuard:
    CID = ("- **CI/deploy** (07-01): deploy-target=`github` RESOLVED. "
           "→ project/foo.md")

    def test_pointer_target_missing_signature_keeps(self, tmp_path):
        # home file exists but does NOT contain the bullet's signature → KEEP
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc(self.CID))
        _write_unrelated_home(tmp_path, "project/foo.md")
        res = roll_recent_state(mem, tmp_path / "archive", max_age_days=7, verify_homing=True)
        assert res["evicted"] == []
        assert "**CI/deploy**" in mem.read_text()          # bullet stays put
        assert not (tmp_path / "archive").exists()          # nothing archived

    def test_pointer_target_has_signature_evicts(self, tmp_path):
        # same bullet, but the home file DOES contain the signature → EVICT
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc(self.CID))
        (tmp_path / "project").mkdir(exist_ok=True)
        (tmp_path / "project" / "foo.md").write_text(
            "# Foo\n\nThe ci/deploy pipeline: deploy-target is `github` now.\n")
        res = roll_recent_state(mem, tmp_path / "archive", max_age_days=7, verify_homing=True)
        assert len(res["evicted"]) == 1
        assert "**CI/deploy**" not in mem.read_text()       # evicted out

    def test_pointer_target_absent_keeps(self, tmp_path):
        # home file does not exist at all → cannot verify → KEEP (conservative)
        bullet = ("- **CI/deploy** (07-01): deploy-target=`github` RESOLVED. "
                  "→ project/missing.md")
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc(bullet))
        res = roll_recent_state(mem, tmp_path / "archive", max_age_days=7, verify_homing=True)
        assert res["evicted"] == []
        assert "**CI/deploy**" in mem.read_text()


def _write_index(root, tree, *names):
    """Write ``<tree>/INDEX.md`` listing ``names`` as relative markdown links
    (project/ / troubleshooting/ style). Key-mode trees need their own body."""
    d = Path(root) / tree
    d.mkdir(parents=True, exist_ok=True)
    body = " | ".join(f"[{n}]({n})" for n in names) + "\n"
    (d / "INDEX.md").write_text(body, encoding="utf-8")
    return d / "INDEX.md"


# ─────────────────────────────────────────────────────────────────────────────
# Gap 60 — INDEX reachability. Homing is necessary, not sufficient: an unlisted
# troubleshooting/ file is signature-homed but DARK once the MEMORY.md bullet
# is gone (archive is not injected). The 2026-08-14 --ignore-pins roll stranded
# 14 files this way. These tests must RED if the provider call is deleted.
# ─────────────────────────────────────────────────────────────────────────────

class TestIndexLists:
    def test_not_an_index_tree_is_none(self, tmp_path):
        (tmp_path / "domain").mkdir()
        (tmp_path / "domain" / "security.md").write_text("x\n")
        assert index_lists(tmp_path, "domain/security.md") is None
        assert index_lists(tmp_path, "gotchas.md") is None

    def test_missing_index_is_none(self, tmp_path):
        # tree opted out — same skip as scan_index_completeness
        _write_home(tmp_path, "project/a.md", "tok")
        assert index_lists(tmp_path, "project/a.md") is None

    def test_listed_link_is_true(self, tmp_path):
        _write_home(tmp_path, "troubleshooting/foo.md", "tok")
        _write_index(tmp_path, "troubleshooting", "foo.md")
        assert index_lists(tmp_path, "troubleshooting/foo.md") is True
        assert index_lists(tmp_path, "troubleshooting/foo.md#why") is True

    def test_unlisted_link_is_false(self, tmp_path):
        _write_home(tmp_path, "troubleshooting/foo.md", "tok")
        _write_home(tmp_path, "troubleshooting/bar.md", "tok")
        _write_index(tmp_path, "troubleshooting", "foo.md")
        assert index_lists(tmp_path, "troubleshooting/bar.md") is False

    def test_substring_filename_does_not_count(self, tmp_path):
        _write_home(tmp_path, "project/foo.md", "tok")
        _write_home(tmp_path, "project/xfoo.md", "tok")
        _write_index(tmp_path, "project", "xfoo.md")
        assert index_lists(tmp_path, "project/foo.md") is False

    def test_key_mode_uses_stem_minus_prefix(self, tmp_path):
        _write_home(tmp_path, "feedback/feedback_no_git_stash.md", "tok")
        _write_home(tmp_path, "feedback/feedback_other.md", "tok")
        d = tmp_path / "feedback"
        d.mkdir(exist_ok=True)
        (d / "INDEX.md").write_text("no_git_stash is the hard gate\n")
        assert index_lists(tmp_path, "feedback/feedback_no_git_stash.md") is True
        assert index_lists(tmp_path, "feedback/feedback_other.md") is False

    def test_unreadable_index_is_false(self, tmp_path, monkeypatch):
        _write_home(tmp_path, "project/a.md", "tok")
        _write_index(tmp_path, "project", "a.md")

        # Do NOT simulate this with idx.chmod(0). CI runs the job container as root,
        # and root bypasses permission bits: the read succeeds, index_lists returns
        # True, and the test fails for a reason unrelated to the code under test.
        # (It passed locally as an unprivileged user and failed only in CI — invisible
        # for four months, because no CI run reached pytest.) A directory in place of
        # the file does not work either: index_lists gates on is_file() first and
        # would return None, not False. Raise from the read so the `except OSError`
        # branch is exercised identically for every user.
        real_read_text = Path.read_text

        def unreadable(self, *args, **kwargs):
            if self.name == "INDEX.md":
                raise PermissionError(13, "Permission denied")
            return real_read_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", unreadable)
        assert index_lists(tmp_path, "project/a.md") is False


class TestIndexReachProvider:
    """should_evict honors index_reach_provider. None skips (existing tests)."""

    def test_provider_false_keeps_even_when_homed(self):
        assert should_evict(EVICTABLE, SEC, 7,
                            home_text_provider=_homed(*EVICTABLE_SIG),
                            index_reach_provider=lambda _t: False) is False

    def test_provider_true_evicts_when_homed(self):
        assert should_evict(EVICTABLE, SEC, 7,
                            home_text_provider=_homed(*EVICTABLE_SIG),
                            index_reach_provider=lambda _t: True) is True

    def test_provider_does_not_override_unhomed(self):
        assert should_evict(EVICTABLE, SEC, 7,
                            home_text_provider=_unrelated,
                            index_reach_provider=lambda _t: True) is False

    def test_ignore_pins_still_needs_index(self):
        b = "- **F**: 📌 `drbd-socket-guard` pins `flannel-mtu`. → project/f.md"
        assert should_evict(b, SEC, 7, home_text_provider=_homed(*EVICTABLE_SIG),
                            ignore_pins=True,
                            index_reach_provider=lambda _t: False) is False


class TestIndexReachRoll:
    """The 08-14 incident: --ignore-pins + homed + unlisted INDEX_TREE target
    must KEEP. Deleting the index_prov= line in roll_recent_state reds these."""

    UNLISTED = ("- **U**: 📌 `drbd-socket-guard` on `flannel-mtu`. "
                "→ troubleshooting/unlisted.md")
    LISTED = ("- **L**: 📌 `drbd-socket-guard` on `flannel-mtu`. "
              "→ troubleshooting/listed.md")

    def _seed_pair(self, tmp_path):
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc(self.UNLISTED, self.LISTED))
        _write_home(tmp_path, "troubleshooting/unlisted.md", *EVICTABLE_SIG)
        _write_home(tmp_path, "troubleshooting/listed.md", *EVICTABLE_SIG)
        _write_index(tmp_path, "troubleshooting", "listed.md")
        return mem

    def test_ignore_pins_keeps_unlisted_troubleshooting_file(self, tmp_path):
        mem = self._seed_pair(tmp_path)
        res = roll_recent_state(mem, tmp_path / "archive", ignore_pins=True)
        texts = [ln.rstrip("\n") for ln in res["evicted"]]
        assert self.UNLISTED not in texts
        assert self.LISTED in texts
        after = mem.read_text()
        assert "**U**" in after
        assert "**L**" not in after

    def test_ignore_pins_evicts_once_index_lists_it(self, tmp_path):
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc(self.UNLISTED))
        _write_home(tmp_path, "troubleshooting/unlisted.md", *EVICTABLE_SIG)
        _write_index(tmp_path, "troubleshooting", "unlisted.md")
        res = roll_recent_state(mem, tmp_path / "archive", ignore_pins=True)
        assert len(res["evicted"]) == 1
        assert "**U**" not in mem.read_text()

    def test_domain_target_does_not_need_index(self, tmp_path):
        b = "- **D**: `drbd-socket-guard` on `flannel-mtu`. → domain/security.md"
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc(b))
        _write_home(tmp_path, "domain/security.md", *EVICTABLE_SIG)
        res = roll_recent_state(mem, tmp_path / "archive")
        assert len(res["evicted"]) == 1

    def test_compound_pointer_keeps_if_any_target_unlisted(self, tmp_path):
        b = ("- **C**: `drbd-socket-guard` on `flannel-mtu`. "
             "→ troubleshooting/listed.md + troubleshooting/unlisted.md")
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc(b))
        _write_home(tmp_path, "troubleshooting/listed.md", *EVICTABLE_SIG)
        _write_home(tmp_path, "troubleshooting/unlisted.md", *EVICTABLE_SIG)
        _write_index(tmp_path, "troubleshooting", "listed.md")
        content = mem.read_text()
        res = roll_recent_state(mem, tmp_path / "archive")
        assert res["evicted"] == []
        assert mem.read_text() == content

    def test_no_index_file_still_evicts_homed(self, tmp_path):
        # existing e2e contract: trees without INDEX.md opted out
        mem = tmp_path / "MEMORY.md"
        mem.write_text(_doc(EVICTABLE))
        _write_home(tmp_path, "project/a.md", *EVICTABLE_SIG)
        res = roll_recent_state(mem, tmp_path / "archive")
        assert len(res["evicted"]) == 1

    def test_targets_helper_false_on_unlisted(self, tmp_path):
        _write_home(tmp_path, "troubleshooting/unlisted.md", *EVICTABLE_SIG)
        _write_index(tmp_path, "troubleshooting", "other.md")
        assert _targets_index_reachable(self.UNLISTED, tmp_path) is False
        _write_index(tmp_path, "troubleshooting", "unlisted.md")
        assert _targets_index_reachable(self.UNLISTED, tmp_path) is True


class TestIndexTreesContract:
    """Two copies of INDEX_TREES / _LISTED_LEFT. If they drift, the deleter
    and the health scanner disagree and Gap 60 reopens silently."""

    def _mn(self):
        from importlib.machinery import SourceFileLoader
        from importlib.util import spec_from_loader, module_from_spec
        path = Path(__file__).parent.parent / "mnemosyne"
        loader = SourceFileLoader("mnemosyne_contract", str(path))
        spec = spec_from_loader(loader.name, loader)
        mod = module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    def test_index_trees_match_mnemosyne(self):
        mn = self._mn()
        assert INDEX_TREES == mn.INDEX_TREES
        assert _LISTED_LEFT == mn._LISTED_LEFT

    def test_listing_agrees_with_scan(self, tmp_path):
        mn = self._mn()
        (tmp_path / "project").mkdir()
        (tmp_path / "project" / "a.md").write_text("# a\n")
        (tmp_path / "project" / "b.md").write_text("# b\n")
        (tmp_path / "project" / "INDEX.md").write_text("- [a](a.md)\n")
        (tmp_path / "troubleshooting").mkdir()
        (tmp_path / "troubleshooting" / "foo.md").write_text("# f\n")
        (tmp_path / "troubleshooting" / "bar.md").write_text("# b\n")
        (tmp_path / "troubleshooting" / "INDEX.md").write_text("- [foo](foo.md)\n")
        (tmp_path / "feedback").mkdir()
        (tmp_path / "feedback" / "feedback_alpha.md").write_text("# a\n")
        (tmp_path / "feedback" / "feedback_beta.md").write_text("# b\n")
        (tmp_path / "feedback" / "INDEX.md").write_text("alpha is listed\n")

        missing = {(t, k) for t, k, kind in mn.scan_index_completeness(tmp_path)
                   if kind == "missing"}
        assert missing == {
            ("project", "b.md"),
            ("troubleshooting", "bar.md"),
            ("feedback", "beta"),
        }
        assert index_lists(tmp_path, "project/a.md") is True
        assert index_lists(tmp_path, "project/b.md") is False
        assert index_lists(tmp_path, "troubleshooting/foo.md") is True
        assert index_lists(tmp_path, "troubleshooting/bar.md") is False
        assert index_lists(tmp_path, "feedback/feedback_alpha.md") is True
        assert index_lists(tmp_path, "feedback/feedback_beta.md") is False
        assert index_lists(tmp_path, "domain/security.md") is None


class TestMultiSectionScope:
    """Gap 66 (2026-08-24, mnemos #259): the roll must scan EVERY ``## Recent
    State`` section, not just the newest.

    The pre-fix scan took the first matching header and ``break``-ed, then walked
    only to the next ``## ``. Live MEMORY.md carried 7 sections, so the roll could
    only ever see 1 of 14 bullets and reported "nothing to evict" regardless of
    pins or homing — which is why the roll kept being written off as a disproven
    byte lever (Gaps 32/60) when the gate itself was working correctly. Scope had
    been left age-shaped by the #123 redesign that replaced the age gate with homing.
    """

    def test_evictable_bullet_in_older_section_is_reached(self, tmp_path):
        mem = tmp_path / "MEMORY.md"
        mem.write_text(
            "# MEMORY\n\n"
            "## Project Files\n\n- **P**: [x](project/p.md) terse index line\n\n"
            "## Recent State (2026-07-20)\n\n- **N**: newest, no pointer\n\n"
            "## Recent State (2026-07-10)\n\n" + EVICTABLE + "\n"
        )
        _write_home(tmp_path, "project/a.md", *EVICTABLE_SIG)
        res = roll_recent_state(mem, tmp_path / "archive", max_age_days=7)
        assert len(res["evicted"]) == 1
        after = mem.read_text()
        assert "**A**" not in after                        # older-section bullet reached
        assert "**N**" in after                            # newest section untouched
        assert "## Recent State (2026-07-10)" in after     # header itself preserved

    def test_newest_section_still_evicts(self, tmp_path):
        """Widening the scope must not regress the original single-section behaviour."""
        mem = tmp_path / "MEMORY.md"
        mem.write_text(
            "# MEMORY\n\n## Recent State (2026-07-20)\n\n" + EVICTABLE + "\n\n"
            "## Recent State (2026-07-10)\n\n- **Z**: no pointer\n"
        )
        _write_home(tmp_path, "project/a.md", *EVICTABLE_SIG)
        res = roll_recent_state(mem, tmp_path / "archive", max_age_days=7)
        assert len(res["evicted"]) == 1
        assert "**A**" not in mem.read_text()
        assert "**Z**" in mem.read_text()                  # unpointered bullet never evicts


class TestSymlinkedMemoryFile:
    """``~/.claude/team-recent-state.md`` is a FILE symlink into the memory repo, and it
    is the documented ``--memory-file``. Two defects hid behind each other (2026-09-30):
    homes resolved against the LINK's parent (``~/.claude/``), so nothing was ever homed
    and every run reported a plausible "nothing to evict"; and had anything evicted,
    ``os.replace`` onto the link would have swapped the symlink for a regular file,
    forking the repo copy."""

    def _link(self, tmp_path, *bullets):
        repo = tmp_path / "repo"
        repo.mkdir()
        real = repo / "team-recent-state.md"
        real.write_text(_doc(*bullets))
        dot = tmp_path / "dotclaude"
        dot.mkdir()
        link = dot / "team-recent-state.md"
        link.symlink_to(real)
        return repo, real, dot, link

    def test_homes_resolve_against_the_real_file_not_the_link(self, tmp_path):
        repo, real, _dot, link = self._link(tmp_path, EVICTABLE)
        _write_home(repo, "project/a.md", *EVICTABLE_SIG)       # home ONLY beside the target
        res = roll_recent_state(link, tmp_path / "archive", max_age_days=7)
        assert len(res["evicted"]) == 1
        assert "**A**" not in real.read_text()

    def test_eviction_writes_through_the_link(self, tmp_path):
        repo, real, dot, link = self._link(tmp_path, EVICTABLE)
        _write_home(repo, "project/a.md", *EVICTABLE_SIG)
        _write_home(dot, "project/a.md", *EVICTABLE_SIG)        # decoy: homing passes either way
        res = roll_recent_state(link, tmp_path / "archive", max_age_days=7)
        assert len(res["evicted"]) == 1
        assert link.is_symlink()                                 # the link survived
        assert link.resolve() == real.resolve()
        assert "**A**" not in real.read_text()                   # the repo copy changed


# ─────────────────────────────────────────────────────────────────────────────
# Gap 93: a protected bullet may leave only into the archive
# ─────────────────────────────────────────────────────────────────────────────

PIN_A = "- 📌 🔴 **alpha bullet that names a distinctive fact** detail a → project/a.md"
PIN_B = "- 📌 ✅ **bravo bullet with its own distinctive claim** detail b → project/b.md"
PLAIN = "- 🔴 **unpinned bullet, recent-roll's to evict** → project/c.md"


class TestPinRemovals:
    def _doc(self, *bullets):
        return "## Recent State (2026-10-24)\n" + "\n".join(bullets) + "\n"

    def test_bare_delete_of_a_pinned_bullet_is_reported(self):
        lost = pin_removals(self._doc(PIN_A, PIN_B), self._doc(PIN_B), keep_text="")
        assert lost == [PIN_A]

    def test_delete_after_archiving_passes(self):
        archive = "## Evicted\n" + PIN_A + "\n"
        assert pin_removals(self._doc(PIN_A, PIN_B), self._doc(PIN_B), archive) == []

    def test_archive_matched_by_headline_after_a_small_edit(self):
        archive = PIN_A.replace("detail a", "older detail") + "\n"
        assert pin_removals(self._doc(PIN_A), self._doc(), archive) == []

    def test_compression_keeps_the_count_and_passes(self):
        shorter = PIN_A.replace(" detail a", "")
        assert pin_removals(self._doc(PIN_A, PIN_B), self._doc(shorter, PIN_B), "") == []

    def test_unpinned_bullets_are_not_protected_outside_gate_files(self):
        assert pin_removals(self._doc(PLAIN, PIN_B), self._doc(PIN_B), "") == []

    def test_gate_files_protect_every_bullet(self):
        assert pin_removals(self._doc(PLAIN, PIN_B), self._doc(PIN_B), "",
                            every_bullet=True) == [PLAIN]

    def test_move_within_the_file_passes(self):
        # the caller adds the post-edit file to keep_text, so a moved line is kept
        new = self._doc(PIN_B) + "## Recent State (2026-10-23)\n" + PIN_A + "\n"
        assert pin_removals(self._doc(PIN_A, PIN_B), self._doc(PIN_B), new) == []

    def test_partial_archive_reports_only_the_unarchived_one(self):
        archive = PIN_A + "\n"
        assert pin_removals(self._doc(PIN_A, PIN_B), self._doc(), archive) == [PIN_B]

    def test_rewrite_plus_delete_counts_the_net_loss(self):
        # one bullet rewritten, one deleted: removed = 2 lines, deficit = 1, 0 kept
        rewritten = PIN_A.replace("detail a", "new detail")
        assert pin_removals(self._doc(PIN_A, PIN_B), self._doc(rewritten), "") != []

    def test_short_generic_headline_is_not_an_identity(self):
        short = "- 📌 **LIVE** one specific fact → project/x.md"
        assert pin_removals(self._doc(short), self._doc(), "**LIVE** elsewhere") == [short]
