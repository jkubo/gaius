"""Pure, opt-in retrieval policies for search. Never write to the fact store."""
from collections import Counter
from itertools import islice
import re

from gaius.scoring import bm25_from_counts


RRF_K = 60
DIVERSITY_POOL = 200
_WORD = re.compile(r"\w+")


class LexicalCorpus:
    """Keep counts for the query terms only. Use identical query/document tokens."""

    def __init__(self, terms):
        self.terms = terms
        self._wanted = set(terms)
        self.df = Counter()
        self.documents = self.length = 0

    def add(self, lower):
        words = _WORD.findall(lower)
        counts = Counter(w for w in words if w in self._wanted)
        self.documents += 1
        self.length += len(words)
        self.df.update(counts.keys())
        return counts, len(words)

    @property
    def average(self):
        return self.length / max(self.documents, 1)

    def score(self, item, *, explain=None):
        return bm25_from_counts(self.terms, item["_counts"], item["_length"],
                                self.df, self.documents, self.average, explain=explain)


def _positive_ranks(items, field):
    """Competition ranks. Ties share a rank, so SQL order cannot break a tie."""
    rank = {}
    for pos, score in enumerate(sorted((i[field] for i in items if i[field] > 0), reverse=True), 1):
        rank.setdefault(score, pos)
    return rank


def fuse_ranks(items):
    """Reciprocal rank fusion over two positive lists. A miss contributes zero."""
    lexical = _positive_ranks(items, "bm25")
    semantic = _positive_ranks(items, "sem_score")
    for item in items:
        a = item["lexical_rank"] = lexical.get(item["bm25"])
        b = item["semantic_rank"] = semantic.get(item["sem_score"])
        item["hybrid"] = sum(1.0 / (RRF_K + rank) for rank in (a, b) if rank is not None)


def _diversify(items, limit):
    """Greedy novelty reranking on a bounded pool of direct hits only.

    A candidate sharing words with an earlier result is downweighted by
    1/(1 + maximum Jaccard overlap). This can at most halve relevance.
    Similar claims including contradictions remain eligible.
    """
    pool = []
    for item in items[:DIVERSITY_POOL]:
        words = _WORD.finditer(item["fact"]["fact_text"].lower())
        pool.append((item, {w[0] for w in islice(words, 256)}, 0.0))
    results = []
    while pool and len(results) < limit:
        ix = max(range(len(pool)), key=lambda i: pool[i][0]["hybrid"] / (1 + pool[i][2]))
        item, chosen, overlap = pool.pop(ix)
        item["diversity_factor"] = 1 / (1 + overlap)
        item["hybrid"] *= item["diversity_factor"]
        results.append(item)
        for i, (other, tokens, prior) in enumerate(pool):
            shared = len(chosen & tokens)
            if shared:
                similarity = shared / (len(chosen) + len(tokens) - shared)
                pool[i] = (other, tokens, max(prior, similarity))
    return results


def select(direct, related, limit, diverse, counts):
    """Preserve direct-before-graph ordering and a single combined result budget."""
    if diverse:
        seen = set()

        def unique(items):
            for item in items:
                body = " ".join(item["fact"]["fact_text"].split())
                if body in seen:
                    counts["duplicate"] += 1
                else:
                    seen.add(body)
                    yield item

        direct = _diversify(list(unique(direct)), limit)
        related = list(unique(related))
    return direct[:limit] + related[:max(0, limit - len(direct))]
