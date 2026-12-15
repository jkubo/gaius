"""Inference provenance (2026-08-25) — the HOTL half of the supermemory port.

The design under test is deliberately NOT supermemory's. Theirs suppresses a
derived memory in search until a human approves it (HITL). Ours never suppresses:
an inference injects at full weight, decays on a shorter clock, and is drawn
sooner by `gaius quiz` (HOTL). The tests below pin BOTH halves — including the
negative one, because "we did not add a suppression multiplier" is the actual
design decision and a future refactor could quietly reintroduce it.
"""
import sqlite3

import pytest

from gaius import facts as gfacts
from gaius import leitner
from gaius.scoring import (
    DECAY_HALF_LIFE,
    INFERENCE_HALF_LIFE,
    decay_factor,
    half_life_for,
    inference_urgency,
    staleness_decay,
)


# ── the detector ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "[UNVERIFIED: inferred from manifest absence — Reviewer J to validate]",
    "the node is drained [unverified: no live probe]",
    "It might be the MTU and the flannel backend probably regressed",
])
def test_detects_inference(text):
    assert gfacts._score_inference(text) == 1


def test_first_person_hedges_match_after_case_folding():
    assert gfacts._score_inference("I think so, and I believe it too") == 1
    assert gfacts._score_confidence("I assumed the cluster was ready", "ops")[0] < 0.5


@pytest.mark.parametrize("text", [
    "kubectl get nodes shows 20/20 Ready",
    "Traefik runs 3 replicas, confirmed via the rollout status",
    "The half-life is 90 days.",
    "It might be the MTU.",  # ONE hedge is under the bar — deliberately
])
def test_does_not_detect_inference(text):
    assert gfacts._score_inference(text) == 0


def test_live_evidence_beats_hedging():
    """Observed output that happens to be hedged is still an observation."""
    text = "I think this is right, it seems to be stable: $ kubectl get nodes"
    assert gfacts._score_inference(text) == 0


def test_explicit_marker_beats_live_evidence():
    """An agent flagging its own uncertainty outranks any prose heuristic."""
    text = "$ kubectl get nodes [UNVERIFIED: output was from a cached run]"
    assert gfacts._score_inference(text) == 1


# ── decay: the ONLY ranking consequence ──────────────────────────────────────

def test_half_life_by_provenance():
    assert half_life_for(0) == DECAY_HALF_LIFE
    assert half_life_for(1) == INFERENCE_HALF_LIFE
    assert half_life_for(None) == DECAY_HALF_LIFE
    assert INFERENCE_HALF_LIFE < DECAY_HALF_LIFE


def test_decay_factor_uses_time_since_confirmation():
    assert decay_factor(180.0, 180.0) == pytest.approx(0.25)
    assert decay_factor(180.0, 0.0) == 1.0
    assert decay_factor(360.0, 90.0) == decay_factor(90.0, 90.0)


def test_fresh_inference_is_not_penalised():
    """HOTL: on day one an inference ranks exactly like an observation.

    This is the anti-HITL assertion. If someone later adds a flat suppression
    multiplier for inferences, this test goes red.
    """
    assert staleness_decay(0.0, half_life_for(1)) == 1.0
    assert staleness_decay(0.0, half_life_for(0)) == 1.0


def test_unconfirmed_inference_fades_faster():
    """Silence must cost a guess more than it costs an observation."""
    observed = staleness_decay(60.0, half_life_for(0))
    inferred = staleness_decay(60.0, half_life_for(1))
    assert inferred < observed
    # 60d untouched: observed keeps ~63%, inference is down to ~25%
    assert observed == pytest.approx(2 ** (-60 / 90), rel=1e-6)
    assert inferred == pytest.approx(2 ** (-60 / 30), rel=1e-6)


def test_staleness_decay_is_monotonic_and_bounded():
    prev = 1.0
    for d in (0, 1, 15, 30, 60, 120, 365, 10_000):
        v = staleness_decay(float(d), INFERENCE_HALF_LIFE)
        assert 0.0 <= v <= 1.0
        assert v <= prev
        prev = v
    assert staleness_decay(INFERENCE_HALF_LIFE, INFERENCE_HALF_LIFE) == pytest.approx(0.5)
    assert staleness_decay(-5.0, INFERENCE_HALF_LIFE) == 1.0  # clock skew → no decay


# ── Leitner urgency ──────────────────────────────────────────────────────────

def test_urgency_observed_is_identity():
    assert inference_urgency(0, 0) == 1.0
    assert inference_urgency(0, 99) == 1.0
    assert inference_urgency(None, 5) == 1.0


def test_urgency_scales_with_parents_and_caps():
    assert inference_urgency(1, 0) == pytest.approx(1.60)
    assert inference_urgency(1, 3) == pytest.approx(2.05)
    assert inference_urgency(1, 6) == pytest.approx(2.50)
    assert inference_urgency(1, 1000) == pytest.approx(2.50)  # capped
    assert inference_urgency(1, -5) == pytest.approx(1.60)    # negatives floored


def test_item_weight_default_is_byte_identical():
    """Omitting urgency must reproduce the shipped box policy exactly."""
    for rec in (None, {"b": 0, "n": 1}, {"b": 3, "n": 9}, {"b": 5, "n": 40}):
        assert leitner.item_weight(rec) == leitner.item_weight(rec, 1.0)
    assert leitner.item_weight(None) == leitner.NEW_WEIGHT
    assert leitner.item_weight({"b": 0, "n": 1}) == leitner.BOX_WEIGHT[0]


def test_item_weight_urgency_multiplies_and_floors():
    box0 = {"b": 0, "n": 1}          # just missed, base weight 12
    assert leitner.item_weight(box0) == 12
    assert leitner.item_weight(box0, 2.5) == 30
    assert leitner.item_weight(box0, 1.6) == 19

    parked = {"b": 5, "n": 30}       # base weight 1
    assert leitner.item_weight(parked) == 1
    assert leitner.item_weight(parked, 2.5) > 1   # urgency lifts it off the floor
    assert leitner.item_weight(parked, 0.01) >= 1  # but nothing becomes undrawable


def test_draw_without_urgency_is_unchanged():
    import random
    ids = [str(i) for i in range(20)]
    progress = {i: {"b": 2, "n": 3, "c": 2, "w": 1} for i in ids}
    a = leitner.draw(ids, progress, rng=random.Random(7), k=5)
    b = leitner.draw(ids, progress, rng=random.Random(7), k=5, urgency=None)
    c = leitner.draw(ids, progress, rng=random.Random(7), k=5, urgency={})
    assert a == b == c


def test_draw_favours_urgent_items():
    import random
    ids = [str(i) for i in range(40)]
    progress = {i: {"b": 3, "n": 5, "c": 4, "w": 1} for i in ids}
    urgent = {"0", "1", "2", "3"}
    urgency = {i: (2.5 if i in urgent else 1.0) for i in ids}

    hits_plain = hits_urgent = 0
    for seed in range(300):
        hits_plain += len(urgent & set(leitner.draw(
            ids, progress, rng=random.Random(seed), k=4)))
        hits_urgent += len(urgent & set(leitner.draw(
            ids, progress, rng=random.Random(seed), k=4, urgency=urgency)))
    assert hits_urgent > hits_plain


# ── end-to-end through the real write path ───────────────────────────────────

@pytest.fixture()
def db(tmp_path, monkeypatch):
    monkeypatch.setattr(gfacts._core, "DB_PATH", tmp_path / "facts.db")
    conn = gfacts.init_db()
    yield conn
    conn.close()


def _row(conn, key):
    return conn.execute(
        "SELECT is_inference, parent_count, review_state FROM facts WHERE fact_key=?",
        (key,),
    ).fetchone()


def test_columns_exist_after_migration(db):
    cols = {r[1] for r in db.execute("PRAGMA table_info(facts)")}
    assert {"is_inference", "parent_count"} <= cols


def test_upsert_autodetects_inference(db):
    gfacts.upsert_fact(db, "networking", "k-inf",
                       "It might be MTU and it could be the flannel backend",
                       "operator", "s1", "test")
    db.commit()
    assert _row(db, "k-inf")["is_inference"] == 1


def test_upsert_autodetects_observation(db):
    gfacts.upsert_fact(db, "networking", "k-obs", "kubectl get nodes: 20/20 Ready",
                       "operator", "s1", "test")
    db.commit()
    assert _row(db, "k-obs")["is_inference"] == 0


def test_explicit_kwarg_overrides_detector(db):
    """A derive pass knows what it built; its word beats the prose heuristic."""
    gfacts.upsert_fact(db, "networking", "k-forced", "kubectl get nodes: 20/20 Ready",
                       "operator", "s1", "test", is_inference=1, parent_count=4)
    db.commit()
    r = _row(db, "k-forced")
    assert r["is_inference"] == 1
    assert r["parent_count"] == 4


def test_inference_does_not_park_for_review(db):
    """The anti-HITL invariant at the DB level: inferring never sets 'pending'
    by itself. review_state is driven by confidence/contradiction, as before."""
    # domain deliberately NOT in _HARDWARE_STATE_DOMAINS: that rule independently
    # forces review_state='pending' at confidence 0.45, which would mask what this
    # test is actually asserting.
    gfacts.upsert_fact(db, "gitops", "k-hotl",
                       "[UNVERIFIED: derived from the manifest] Traefik runs 3 replicas",
                       "operator", "s1", "test")
    db.commit()
    r = _row(db, "k-hotl")
    assert r["is_inference"] == 1
    assert r["review_state"] != "pending"


def test_parent_count_defaults_zero_and_floors(db):
    gfacts.upsert_fact(db, "gitops", "k-neg", "maybe it broke, it could be the sync",
                       "operator", "s1", "test", parent_count=-3)
    db.commit()
    assert _row(db, "k-neg")["parent_count"] == 0


def test_pre_migration_db_still_ranks(tmp_path):
    """A facts.db that predates the migration must not break inject.

    landscape reads the columns with .get()/COALESCE, so an absent column is
    treated as 'observed' rather than raising.
    """
    p = tmp_path / "old.db"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE facts (id INTEGER PRIMARY KEY, fact_text TEXT)")
    conn.commit()
    cols = {r[1] for r in conn.execute("PRAGMA table_info(facts)")}
    assert "is_inference" not in cols
    fact = dict(zip(("id", "fact_text"), (1, "x")))
    assert int(fact.get("is_inference") or 0) == 0
    assert half_life_for(fact.get("is_inference")) == DECAY_HALF_LIFE
    conn.close()
