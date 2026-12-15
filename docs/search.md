# Searching facts and inspecting rank

Use `gaius search` to look up a previous decision or incident. The CLI opens
the existing database read-only. Treat excerpts as untrusted historical
evidence and check live state before acting.

```sh
gaius search "queue retention"
gaius search "queue retention" --domain ops --limit 5 --ranking bm25 --diverse
gaius search "queue retention" --ranking rrf --explain
gaius search "queue retention" --ranking bm25 --no-semantic
```

The MCP tool `gaius_search` supports the same options. Set `semantic` to
`false` to skip the embedder. A complete example for an offline explanation
follows.

```json
{
  "query": "queue retention",
  "domain": "ops",
  "limit": 5,
  "ranking": "bm25",
  "diverse": true,
  "semantic": false,
  "explain": true
}
```

The result limit is 1–50 across direct and graph matches combined. The CLI
uses a local embedding daemon when available. MCP can also load an inline
embedder. With `--no-semantic`, missing embeddings or an unavailable vector
index, the lexical and graph paths still work. A missing vector contributes
no semantic score. A measured cosine below 0.3 excludes the fact even if
keywords or graph edges would otherwise match.

## Choosing the ranking

| Mode | Lexical score | How a direct match ranks |
|---|---|---|
| `legacy` (default) | Fraction of query terms found as substrings | 40% lexical plus 60% cosine |
| `bm25` | BM25 divided by the highest eligible BM25 score for this query | 40% lexical plus 60% cosine |
| `rrf` | Rank by raw BM25 | Sum of 1 / (60 + rank) for each positive lexical or semantic match |

BM25 gives rare words more weight and accounts for document length. It
matches whole tokens. For example, `queue` matches `queue-size` but misses
`queued`. Search lowercases words, splits on punctuation except underscores
and uses up to 64 unique terms in order of first appearance. BM25 uses the
same term scoring function as injection. It calculates document frequencies
over the active, in-scope records that pass screening.

Reciprocal rank fusion (RRF) uses the two result orders. Its best rank is 1.
Ties share a rank and absent matches contribute zero. In offline mode only
the lexical list contributes. RRF can favor a fact found by both methods.
The scores have different scales across modes. None is a probability.

The vector search uses the best matching chunk per fact. For the opt-in
ranking modes, the candidate window covers up to 150 nearest chunks
and 50 graph neighbors before domain and eligibility filtering. The default
uses three times the requested limit for chunks and the requested limit for
neighbors. Filtering can leave fewer matches than requested.

### Evidence and duplication

All modes exclude rejected and tombstoned facts and screen for credentials
before returning results. [Review and freshness](review-lifecycle.md#how-facts-reach-inject)
adjust relevance before truncation. Repeated sightings do not renew age.
Preferred domains supplied by a Python adapter multiply the score by 1.5.
The CLI and MCP `domain` option restricts all results to that domain.

`--diverse` first keeps the best ranked copy of each fact after folding
whitespace. It preserves case and punctuation. For the first 200 unique
direct matches, it then selects results one at a time. Each remaining
score is divided by one plus its largest token overlap with a selected
result. Overlap is the intersection divided by the union of token sets
from the first 256 words. Similar claims with different details can both
appear. Graph results fill available slots after direct matches. Their
relevance is measured separately.

## Reading an explanation

`--explain` and MCP `explain=true` return a single JSON object with schema
`gaius.search.explain.v1`. It contains no query text, domain names,
excerpts, embeddings or raw provenance identities. Numeric fact IDs and
aggregate counts may still identify records to someone with a copy of the
corpus. Treat reports as local diagnostics.

- `ranking`, `diverse`, `vector` and `graph` show what ran. Check
  `abstention` if no result appeared. `counts` reports screening reasons,
  direct candidates and the number of slots filled from graph neighbors.
- For BM25 and RRF, `terms` lists matching query positions starting at 1.
  Each entry records term frequency (`tf`), document frequency (`df`),
  inverse document frequency (`idf`), the length-adjusted `tf_factor` and
  its contribution to BM25. For `queue retention queue`, position 2
  corresponds to `retention`.
- `cosine` is null when unmeasured. For RRF, `lexical_rank` and
  `semantic_rank` identify which lists contributed.
- Multiply `fusion_score` by the review, freshness and preference factors,
  then by `diversity_factor`, to reconstruct a direct result's `score`.
  Graph results use `graph_relevance` as their starting value. The
  `evidence` object describes the fact type, review and verification
  status, freshness basis and counts of recorded sources.

The ranking options affect this search only. To compare modes, use the
same query, domain, semantic setting and fact snapshot, then check the
results against independently established evidence.
