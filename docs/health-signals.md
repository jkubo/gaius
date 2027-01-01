# Reading Gaius health signals

A sample summarizes the preceding 24 hours by default. The sampler reads the
facts and telemetry databases and asks the optional local rank worker for
status. It emits counts, timings, rates and fixed category names. It does not
retain prompts, fact bodies, paths, identities or session IDs.

A hook can measure how much context it emitted. It cannot establish whether
the agent used it, whether it prevented an error or whether the task improved.
Use a controlled comparison with recorded outcomes for those questions.

## Sample fields

`ts` is the Unix time in seconds at the end of the sample. `hours` is the
lookback. The interval excludes the start and includes the end. Rates range
from 0 to 1. A missing section or undefined rate is `null`. Quantiles use
nearest rank. A p95 from very few timings may simply be the slowest request.

| Section | Population and interpretation |
| --- | --- |
| `facts`, `task_coverage`, `block_events` | Numeric counts from `gaius doctor`. Facts and task outcomes describe the whole store. Block events cover the lookback. |
| `delivery[]` | One row per harness and hook event. Unknown names collapse to `other`. `attempts` counts starts. `eligible` excludes short, duplicate, command, resume and disabled skips, unknown statuses and pending starts. Unfinished starts aged 60 seconds count as interruptions. |
| `retrieval` | `traces`, `first_ts` and `last_ts` describe valid retained traces. `invalid` counts unusable rows. `eligible` excludes disabled retrieval. `completed` counts warm and direct retrievals. `empty_rate` uses completed retrievals, including deliberate abstentions. |
| `retrieval.context_policies` | Completed warm and direct rankings by effective policy, including manual previews. Older traces count as classic. `excluded` reports policy filter counts. The separate `delivery` section identifies actual clients. |
| `stages` | Each of `corpus`, `warm`, `direct`, `embedding`, `memory` and `other` reports `n`, `p50_ms` and `p95_ms`. Warm and direct split corpus time. Embedding excludes disabled queries. Memory includes scanning notes and computing missing note vectors. |
| `attribution` | `n` counts successful or no-match prompt hooks linked to complete, consistent stage timings. Each trace contributes once. `other` time is the residual per matched request after subtracting the three retrieval stages. It can include process startup and other hook actions. |
| `worker` | Point-in-time status and process counters for hits, loads and entries. Offline can mean idle, absent or unreachable. These counters reset on restart. |

Hook `timeout_rate`, `error_rate`, `clip_rate`, `empty_rate`, `inline_rate`,
`linked_rate` and `trace_linked_rate` use eligible attempts. Errors include
interruptions, unavailable commands and missing session IDs. A link records
a child event ID. A trace link also requires a retained trace. Hook quantiles
include timed failures. An empty child response differs from a valid no-match
result.

`trace_coverage` counts matching traces over completed child prompt events,
including no-match events. Only the latest 1,000 traces within seven days are
available. Expiration can reduce coverage. `fallback_rate` uses worker attempts
(warm results plus reported fallbacks). Direct calls that never contacted the
worker do not count. `fallback_reasons` separates refreshes, version mismatches
and worker errors.

Evidence rates use selected fact appearances. Conflicts and failed checks can
overlap, so `at_risk` counts their union. Counts of multiple sessions, agents or
model families show breadth of observation. A shared source can still be wrong.

## Assessment thresholds

These are initial operational thresholds. Alerts identify a condition worth
checking. They do not cause an automatic deployment or policy change.

- With at least 20 eligible attempts per hook, 5% timeouts or errors warn and
  20% are critical. Clipping warns at 10%. Prompt p95 warns at six seconds
  across at least 20 timings, leaving two seconds under the usual hook timeout.
- With at least 20 observations for the relevant denominator, corpus
  unavailability warns at 5%, worker fallback and embedding unavailability at
  20%. Trace coverage below 80%, empty selections at 90% and unverified
  selections at 80% prompt investigation. Check retention, policy and
  deduplication before loosening relevance or evidence requirements.
- Any selected conflict or failed check triggers review, even with few samples.
  A missing facts summary warns. Missing observations or traces are informational.

## When to profile

Hourly samples overlap. Sustained alerts require **three disjoint 24-hour
windows**, with endpoints 24 to 26 hours apart. Each needs at least 30 linked
prompt timings. At least five and at least 5% must take four seconds or longer.
The same stage must account for more than half the elapsed time on at least
60% of slow requests in every window. This comparison uses individual
requests because different stages can have different tail requests.

If corpus time dominates, profile database waits, worker refreshes and CPU
time in ranking separately before considering a language change. If embedding
dominates, inspect the embedding service. Memory delays merit checking file
scans and vector cache misses. Residual delays merit tracing hook startup and
other work. These measurements do not include the agent's generation time.
Timed-out hooks may have no child trace, so always check their rate separately.
