"""gaius.scoring — ranking primitives: TF-IDF, BM25, decay, boosts, domain stats.

Pure scoring math plus the per-domain session-stats file (domain_stats.json in
the corpus dir). Consumed by the retire/index pipeline and by landscape's
cmd_inject ranking via the _core facade.

Facade convention (see ARCHITECTURE.md): shared hub symbols are imported from
gaius._core at the top; _core re-imports this module's public symbols in the
Phase-A zone of the FACADE RE-EXPORTS block.
"""
import json
import math
import re
from collections import Counter

# imports from gaius._core (shared hub) — circular-by-design, see ARCHITECTURE.md
from gaius._core import CORPUS_DIR

from gaius.extract import (
    SECTION_HEADERS, DECISION_KEYWORDS, DOMAIN_KEYWORDS, tag_domains_from_specs,
)

# TF-IDF scoring configuration
DECAY_HALF_LIFE = 90.0          # days — confidence halves without reconfirmation
INFERENCE_HALF_LIFE = 30.0      # days — a DERIVED fact halves 3x faster (see below)
CROSS_AGENT_MULTIPLIER = 1.5    # bonus when any two DISTINCT agents confirm
                                # (not a fixed pair — the check is on agent
                                #  identity, so claude+grok counts as much as
                                #  claude+gemini. See maturity.principal_b.)
BOOTSTRAP_THRESHOLD = 20        # sessions per domain before scoring applies
DOMAIN_STATS_FILE = "domain_stats.json"


# ── Query Boosting (hybrid BM25 + TF-IDF) ────────────────────────

def extract_quoted_phrases(text: str) -> list[str]:
    """Extract 'quoted' and "double-quoted" phrases from query text."""
    phrases = []
    for pat in [r"'([^']{3,60})'", r'"([^"]{3,60})"']:
        phrases.extend(re.findall(pat, text))
    return [p.strip().lower() for p in phrases if len(p.strip()) >= 3]


def quoted_phrase_boost(phrases: list[str], fact_text: str) -> float:
    """Boost score if quoted phrases appear verbatim in fact. Returns 0.0-1.0."""
    if not phrases:
        return 0.0
    text_lower = fact_text.lower()
    hits = sum(1 for p in phrases if p in text_lower)
    return min(hits / len(phrases), 1.0)


def extract_infra_entities(query: str) -> list[str]:
    """Extract once per query, even when keyword scoring every fact."""
    return re.findall(r'k8s-[\w-]+|\w+-api|\w+-fwd-[\w-]+', query.lower())


def infra_entity_boost(query: str, fact_text: str) -> float:
    """Boost if infrastructure entity names from query appear in fact."""
    return quoted_phrase_boost(extract_infra_entities(query), fact_text)


# ── Semantic abstention floor ────────────────────────────────────────────────
# A known cosine below this is EXCLUDED from inject/search results, not
# down-weighted. The previous `score *= 0.1` / `hybrid = 0.4 * kw * 0.1`
# penalty still left sub-floor facts occupying a non-empty top-K.

SEMANTIC_COSINE_FLOOR = 0.3


def below_semantic_floor(cosine_sim, floor: float = SEMANTIC_COSINE_FLOOR) -> bool:
    """True when a *known* cosine is below the abstention floor.

    ``None`` means no semantic score (embeddings unavailable, or this fact has
    none) and does not abstain — keyword ranking still applies. A cosine of
    0.0 is a known orthogonal score and does abstain (inject path).
    """
    return cosine_sim is not None and cosine_sim < floor


def rank_hybrid_with_floor(items, limit: int = 10, floor: float = SEMANTIC_COSINE_FLOOR):
    """Rank hybrid keyword+semantic items; drop those below the cosine floor.

    ``sem_score`` of 0 or missing is "no semantic signal" (KNN miss / embeddings
    unavailable): the hybrid formula still runs (``0.4*kw + 0.6*0``) so
    keyword-only search keeps working. A strictly-positive cosine below
    ``floor`` is an abstention — the item is omitted, not ``*0.1``-penalized
    into a padded top-K.

    Returns a (possibly empty) list of at most ``limit`` items, each with
    ``hybrid`` set. Never pads.
    """
    ranked = []
    for item in items:
        sem = item.get("sem_score") or 0.0
        if 0 < sem < floor:
            continue
        hybrid = 0.4 * float(item.get("kw_score") or 0.0) + 0.6 * sem
        if hybrid <= 0:
            continue
        item["hybrid"] = hybrid
        ranked.append(item)
    ranked.sort(key=lambda x: x["hybrid"], reverse=True)
    return ranked[:limit]


# ── TF-IDF Scoring ───────────────────────────────────────────────────────────

def compute_tfidf(term_freq: int, doc_freq: int, total_docs: int) -> float:
    """Standard TF-IDF: tf * log(N / df)."""
    if doc_freq == 0 or total_docs == 0:
        return 0.0
    return term_freq * math.log(total_docs / doc_freq)


def decay_factor(age_days: float, last_confirmed_days: float, half_life: float = DECAY_HALF_LIFE) -> float:
    """Compatibility signature. Decay on the elapsed time since evidence."""
    return staleness_decay(last_confirmed_days, half_life)


def estimate_tokens(text: str) -> int:
    """Approximate token count (chars / 4)."""
    return max(1, len(text) // 4)


# ── Inference provenance (HOTL) ──────────────────────────────────────────────
#
# The pair below is the whole policy for a DERIVED fact, and both halves are
# chosen to keep the human ON the loop rather than IN it.
#
# The rejected alternative (supermemory's) is a flat suppression multiplier:
# rank an inferred fact below a stated one until someone approves it. That
# reads as conservative and is actually the opposite — it is a permanent,
# silent demotion that no amount of elapsed time resolves, so an un-reviewed
# corpus quietly splits into a trusted tier and a shadow tier nobody ever
# clears. gaius already ships the honest version of "this may be wrong":
# time. So an inference is not down-weighted at all on day one — it simply
# runs a faster clock, and gets asked about sooner.

def half_life_for(is_inference) -> float:
    """Decay half-life in days for a fact, by provenance.

    Observed → DECAY_HALF_LIFE (90d). Derived → INFERENCE_HALF_LIFE (30d).
    """
    return INFERENCE_HALF_LIFE if is_inference else DECAY_HALF_LIFE


def staleness_decay(last_confirmed_days: float, half_life: float) -> float:
    """Decay by elapsed time since evidence, clamping clock skew to zero."""
    d = max(0.0, float(last_confirmed_days))
    if d <= 0:
        return 1.0
    return math.exp(-(math.log(2) / half_life) * d)


def inference_urgency(is_inference, parent_count: int = 0) -> float:
    """Leitner draw-weight multiplier for a fact. 1.0 = no change.

    An observed fact is 1.0 — the box policy alone schedules it. A derived fact
    is boosted so it surfaces in `gaius quiz` sooner, because an unreviewed
    guess is worth a human's attention before an unreviewed observation is.

    `parent_count` scales the boost with diminishing returns: a fact derived
    from six others is load-bearing — more of the corpus leans on it, so a wrong
    one costs more — while a bare inference with no recorded parents still
    clears 1.0. Capped so a high parent_count can never starve the rest of the
    deck; this multiplies a draw weight, it is not a queue-jump.

        parents:   0     1     2     3     4     6+
        urgency:  1.60  1.75  1.90  2.05  2.20  2.50
    """
    if not is_inference:
        return 1.0
    p = max(0, int(parent_count or 0))
    return min(2.5, 1.6 + 0.15 * p)


def compute_entry_tfidf_score(entry: dict, doc_freq: dict, total_docs: int) -> float:
    """Compute TF-IDF score for a staged summary entry using decision keywords."""
    text = " ".join(
        (entry.get("sections", {}).get(k, "") or "").lower()
        for k, _ in SECTION_HEADERS
    )
    if not text.strip():
        return 0.0

    # TF: count of decision keywords in this entry
    words = text.split()
    tf = Counter(w for w in words if w in DECISION_KEYWORDS)

    score = 0.0
    for term, freq in tf.items():
        df = doc_freq.get(term, 0)
        score += compute_tfidf(freq, df, total_docs)
    return score


def build_doc_freq(entries: list) -> dict:
    """Build document frequency counts for decision keywords across all entries."""
    doc_freq = Counter()
    for entry in entries:
        text = " ".join(
            (entry.get("sections", {}).get(k, "") or "").lower()
            for k, _ in SECTION_HEADERS
        )
        words_in_doc = set(text.split())
        for kw in DECISION_KEYWORDS:
            if kw in words_in_doc:
                doc_freq[kw] += 1
    return dict(doc_freq)


def bm25_score(query_terms: list[str], entry: dict, doc_freq: dict, total_docs: int, avg_len: float,
               k1: float = 1.5, b: float = 0.75) -> float:
    """BM25 relevance score for an entry against a query.

    Uses query terms from --task description to rank entries by task relevance.
    Returns score >= 0.0 (higher = more relevant to the query).
    """
    if not query_terms:
        return 0.0

    text = " ".join(
        (entry.get("sections", {}).get(k, "") or "").lower()
        for k, _ in SECTION_HEADERS
    )
    if not text.strip():
        return 0.0

    words = text.split()
    doc_len = len(words)
    tf_counts = Counter(words)

    return bm25_from_counts(query_terms, tf_counts, doc_len, doc_freq, total_docs, avg_len, k1, b)


def bm25_from_counts(query_terms, tf_counts, doc_len, doc_freq, total_docs, avg_len,
                     k1=1.5, b=0.75, *, explain=None):
    """Shared term arithmetic for injection and tokenized fact search."""
    score = 0.0
    for position, term in enumerate(query_terms, 1):
        tf = tf_counts.get(term, 0)
        df = doc_freq.get(term, 0)
        if tf == 0:
            continue
        # IDF with smoothing — positive even when df == total_docs
        idf = math.log((total_docs - df + 0.5) / (df + 0.5) + 1.0)
        # BM25 TF normalization
        tf_norm = tf * (k1 + 1) / (tf + k1 * (1 - b + b * doc_len / max(avg_len, 1)))
        score += idf * tf_norm
        if explain is not None:
            # Positions refer to the caller's term order. Never export text.
            explain.append(dict(position=position, tf=tf, df=df, idf=idf,
                                tf_factor=tf_norm, contribution=idf * tf_norm))

    return score


def _build_bm25_doc_freq(entries: list, query_terms: set) -> tuple[dict, float]:
    """Build doc-frequency counts and avg doc length for BM25 query terms."""
    df: dict[str, int] = Counter()
    total_len = 0
    for entry in entries:
        text = " ".join(
            (entry.get("sections", {}).get(k, "") or "").lower()
            for k, _ in SECTION_HEADERS
        )
        words = text.split()
        total_len += len(words)
        df.update(set(words).intersection(query_terms))
    avg_len = total_len / len(entries) if entries else 1.0
    return dict(df), avg_len


def load_domain_stats() -> dict:
    """Load per-domain session counts from corpus directory."""
    stats_path = CORPUS_DIR / DOMAIN_STATS_FILE
    if stats_path.exists():
        try:
            with open(stats_path) as f:
                return json.load(f)
        except Exception:
            pass
    return {}


def save_domain_stats(stats: dict):
    """Save per-domain session counts to corpus directory."""
    CORPUS_DIR.mkdir(parents=True, exist_ok=True)
    stats_path = CORPUS_DIR / DOMAIN_STATS_FILE
    with open(stats_path, "w") as f:
        json.dump(stats, f, indent=2)


def update_domain_stats(entries: list) -> dict:
    """Recompute per-domain session counts from staged entries."""
    stats = {}
    seen_sessions = {}  # domain -> set of session_ids
    for entry in entries:
        domains = tag_domains_from_specs(" ".join(
            (entry.get("sections", {}).get(k, "") or "")
            for k, _ in SECTION_HEADERS
        ), DOMAIN_KEYWORDS)
        sid = entry.get("session_id", "")
        for dom in domains:
            if dom not in seen_sessions:
                seen_sessions[dom] = set()
            seen_sessions[dom].add(sid)
    for dom, sids in seen_sessions.items():
        stats[dom] = {"session_count": len(sids)}
    save_domain_stats(stats)
    return stats
