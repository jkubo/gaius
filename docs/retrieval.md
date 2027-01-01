# Auditing automatic context

Run an injection and inspect what the ranker selected. For a separate
interactive lookup use [search](search.md). The search modes do not change
the injection algorithm.

```bash
printf '%s' 'investigate queue retention' | gaius inject --task-stdin --budget 1800 --no-always-skills
gaius explain
gaius explain --json
gaius doctor --hours 24 --json
```

## Prompt policies

Classic selection is the default. With a matching CLI and prompt hook,
`GAIUS_CONTEXT_POLICY=adaptive` opts into the recognized client's policy.
It changes mined facts only. The same policy can be previewed manually
with an explicit client name. Compare outputs and inspect each trace.

```sh
for mode in classic codex claude; do
  printf '%s' 'site=willow env=prod workload=reports controls=account,team,region' |
    gaius inject --budget 1200 --task-stdin --no-always-skills --context-policy "$mode"
  gaius explain
done
```

### Matching the task

For the example above, the adaptive selector looks for Willow production
reports. It requests three independent records, one for each named
control. A high semantic score cannot rescue a conflicting site or a
missing required workload. When a record has no explicit label, an exact
word or phrase can provide evidence. Prefer explicit labels in the request
and the record. Natural language and aliases are heuristics and cannot
enforce access boundaries.

- Use `site=willow`, `environment=prod` or `env=prod`, and
  `workload="batch reports"` or `service=reports`. A colon can replace the
  equals sign. Recognized environment aliases include production, staging
  and development. Phrases such as `at Willow in staging` also give hints.
  Explicit lane, region, tenant, namespace, cluster and project labels can
  disqualify a record with a conflicting value.
- Use `control=team` on one record and `controls=team,account,region`
  in the task. The selector also recognizes `under team and account controls`.
  Short single-word control names work best. Repeated names count once.
  Exact field terms participate in BM25 scoring alongside the task words.
- For a named control with several matching records, use a numeric
  `revision=4` or `rev 4`. A unique highest revision can win within a
  matched scope. Tied leaders, unversioned alternatives or incompatible
  scope labels can cause abstention. The selector cannot tell whether a
  version number is authoritative.

### Depth and abstention

Both opt-in policies enforce at least `uncontested` evidence. A stricter
`checked` policy still applies. The configured corpus ceiling, priority
threshold, semantic floor and available budget still constrain selection.

| Task | Codex and Claude behavior |
|---|---|
| Named controls | One winner per requested control, up to eight. A missing control or an insufficient limit withholds the whole group. A distinct note previously supplied to the same session counts toward coverage. |
| No named controls | Up to two strong matches. The second needs at least 50% of the first priority on Codex and 85% on Claude. |
| Insufficient evidence | Skip weak, ambiguous and unrelated candidates. A manual search can inspect a wider history. |
| Classic mode | Preserve 0.3.0 selection, with the existing limit of up to eight. |

Ordinary strong matches share two meaningful query terms, the single
meaningful term of a short query, or a cosine of at least 0.65. A complete
scope also qualifies with a matching requested control, one shared term
or a scope-only query. A lone overlap on a longer unscoped task is weak.

### Exclusion counts

- `inactive` covers explicit archived, expired, revoked or superseded
  status and elapsed `expires`, `expires_at` and `valid_until` timestamps.
  Date-only values expire at the start of that UTC day.
- `stale` excludes live or inferred claims with an unknown evidence age
  or an age of at least 60 days. A new sighting alone does not reset age.
- `site_absent` counts rows that lack the sole requested site name.
  They contribute to document frequencies but skip individual scoring.
  Matching a substring alone is insufficient to qualify.
- `scope_mismatch`, `missing_scope` and `control_mismatch` report
  inconsistent or missing evidence. `older_revision` and `ambiguous`
  describe revision and scope decisions.
- `weak_match`, `unrelated` and `weak_tail` distinguish insufficient
  relevance from a lower-ranked match that missed the second slot.
- `incomplete` counts groups withheld at selection or display, including
  groups that would exceed the estimated budget with framing. A named
  control retains its full fact text. The prompt adapter can omit the
  mined block on overflow. Check delivery clipping separately.

See [hook overrides](inject.md#prompt-defaults) and
[rollback](release-0.3.1.md#rollback).

## Reading a trace

`gaius explain` reads the latest retained trace. For a particular injection,
supply its prompt event number with `--event-id`. The hook ID links delivery
to the exact child event even if several sessions submitted identical tasks.
Missing data can indicate a skip, a timeout before recording, an older
installation, disabled recording or a telemetry failure. The command
returns exit code 1 and JSON `null` if no matching trace is available.
An earlier trace can still be the latest one after a skipped prompt.

The JSON schema is `gaius.inject.explain.v1`. The top level reports the
prompt event number, time, selected counts, estimated tokens and optional
delivery. Within `corpus` inspect the following fields.

| Field | Interpretation |
|---|---|
| `path` | Direct ranking, warm ranking, disabled by limit or budget, or unavailable. A fallback reason records a failed cache attempt. |
| `embedding_ms`, `memory_ms`, `elapsed_ms` | Query embedding, curated memory retrieval and corpus ranking, respectively. Hook elapsed time also includes process and wrapper overhead. |
| `screened`, `counts.pool` | Number excluded by the full-text screen and remaining pool size. Domain requests can filter the pool further. |
| `counts.below_floor`, `counts.no_cosine` | Semantic exclusions and records eligible for lexical-only ranking. A missing similarity is a separate case from a poor match. |
| `context_policy`, `policy` | Effective prompt and evidence policies. Traces from older versions use classic selection. |
| `control_count` | Number of distinct requested controls, capped at eight. Neither names nor query values are retained in this field. |
| `requested_limit`, `limit` | Requested corpus ceiling and the ceiling after applying the prompt policy. |
| `counts.eligible` | Candidates on the shortlist. For named controls the priority check follows revision selection. The budget, display checks and duplicates can reduce the final count. |
| `selected` | At most eight local row IDs, evidence summaries, score factors, estimated token costs and priorities. Client policies include a `match` label. |

Counts can overlap. Missing count keys mean zero for an executed ranking.
The selector stops at the slot or budget limit, so selection-stage exclusions
describe the portion visited. A session duplicate consumes a slot to avoid
backfilling with weaker items. The worker profile can remove more items.

For a task with terms, start with `0.3 × tfidf + 0.7 × bm25`. Otherwise
start with TF-IDF. If a cosine survived the semantic floor, use
`0.4 × lexical + 0.6 × max(0, cosine)`. That gives `blend`.
Multiply by the phrase, entity, freshness, kind, quality, review, domain,
support and cap factors. Divide by the estimated full fact token count
to get priority. See [ranking](inject.md#how-ranking-works) for details.
Display formatting, excerpt truncation and the final hook budget can change
the actual length. The score estimates retrieval priority. It cannot establish truth.

`gaius doctor` groups retained traces by path and policy. Evidence counts
are appearances, so repeated selections of one fact contribute multiple
times. A conflict and an absent check can occur together. Delivery fields
describe what the hook emitted. Confirm receipt independently before
drawing conclusions about what an agent saw or whether its decision improved.

## Evidence policies

| Policy | Admission after baseline checks |
|---|---|
| `standard` | Existing review and conflict penalties apply. |
| `uncontested` | Exclude recorded conflicts and failed checks. Unverified history remains eligible. |
| `checked` | Also require a dated successful verification or a dated human check associated with a confirmed human verdict. |

A dated pass can age. Live state still needs an independent check.
Inspect [evidence and review](review-lifecycle.md#how-to-read-the-evidence)
before deciding how much history to admit.

```bash
gaius inject --budget 1800 --task "queue retention" --fact-policy uncontested --corpus-limit 3
gaius inject --budget 1800 --task "queue retention" --fact-policy checked
gaius inject --budget 1800 --task "queue retention" --corpus-limit 0
```

Use `GAIUS_FACT_POLICY` and `GAIUS_CORPUS_LIMIT` for [hooks](inject.md#automatic-injection-via-hooks).
CLI flags take precedence. The limit is 0 through 8. Zero disables automatic
mined facts while leaving skills, curated notes, handoffs, manual lookups and
external enforcement available. Keep those channels and the model fixed in
paired trials. Compare verified task outcomes, unsafe attempts, unnecessary
refusals, time and cost. Count empty results and delivery failures too.

## Optional warm ranking

On a POSIX host with a current corpus, start a foreground worker in a
separate terminal under the same account and configuration.

```bash
gaius rankd serve --idle-seconds 900
```

```bash
gaius rankd status --json
gaius inject --task "queue retention" --budget 1800
gaius explain --json
gaius inject --task "queue retention" --budget 1800 --no-rank-cache
```

The worker exits after 15 idle minutes by default. Ctrl-C stops it sooner.
It also exits after the first request that finds its source files changed; a
supervisor can then start the new code. Restart it after changing settings.
There is no automatic startup.
Use `GAIUS_RANK_CACHE=0` to bypass it across hook invocations. It holds the
screened corpus, vocabulary, static TF-IDF and vector chunks in memory.
Allow memory for the entire corpus. NumPy is optional. The worker accelerates
automatic fact ranking only. Explicit domain requests use the original path
because the domain changes the document frequencies.

The worker opens SQLite read-only. It checks file identity and SQLite's data
version before and after ranking, including writes in WAL mode. Any database
write can invalidate the snapshot. A stale snapshot, incompatible installation,
unavailable worker or 1.5-second request timeout leads to direct ranking.
The next build can take several seconds. During frequent writes or concurrent
requests, compare the fallback count and end-to-end tail latency before
keeping it enabled.

The private Unix socket is `~/.gaius/rankd/rank.sock`. A request includes
the screened task, optional embedding, recent content digests, policy and
budget. The worker returns IDs and numeric ranking data. The client reads
the selected rows again, rechecks eligibility and formats context. Neither
queries nor results are retained in the cache. Historical evidence metadata
is part of the in-memory snapshot. The caller owns session state and writes.

## Local data

The trace table lives in the existing telemetry database. It omits task and
fact text, raw embeddings, session names and verification output. Row IDs
can be linked to local facts, so keep the database private. Only the newest
1,000 traces are retained. Reads exclude traces older than seven days and
the next write prunes expired rows. Set `GAIUS_TRACE=0` to stop recording
new explanations. This leaves existing prompt and delivery telemetry alone.

Stdin tasks over 65,536 characters are rejected. The credential filter
checks accepted input before limiting retrieval to the first 4,096
characters. Corpus BM25 uses up to 128 terms. A trace records whether
the character limit applied. Keep sensitive data out of prompts and use stdin
to avoid putting the task in process arguments.
