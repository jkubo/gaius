# gaius provider for MemoryBench

Runs gaius as a provider inside [supermemoryai/memorybench](https://github.com/supermemoryai/memorybench)
(MIT), so gaius's retrieval can be scored head-to-head against Supermemory,
Mem0, Zep, and the filesystem/RAG baselines on LongMemEval, LoCoMo, and ConvoMem —
with the same judge, the same questions, and the same MemScore triple
(accuracy / latency / context tokens).

## Why this exists

gaius already scores itself on LongMemEval-S (`benchmarks/bench_longmemeval.py`,
hit@10 98.6% at turn-hybrid). That is a real third-party benchmark, but it is
*our* harness reading it. MemoryBench is someone else's harness, with other
providers already wired into it, and it reports a **context-token** axis that
gaius's own benchmarks do not measure at all. That axis is the one gap the
teardown identified where Supermemory publishes and gaius does not.

## Installing into a memorybench checkout

The provider is written against memorybench's `Provider` interface verbatim, so
it drops in — but memorybench's `ProviderName` is a **closed union**, which means
two upstream one-line edits are required. There is no plugin registry to avoid
them.

```bash
git clone https://github.com/supermemoryai/memorybench && cd memorybench
bun install
mkdir -p src/providers/gaius
cp /path/to/gaius/integrations/memorybench/gaius/index.ts src/providers/gaius/
```

Then:

**1. `src/types/provider.ts`** — add `"gaius"` to the union:

```diff
-export type ProviderName = "supermemory" | "mem0" | "zep" | "filesystem" | "rag"
+export type ProviderName = "supermemory" | "mem0" | "zep" | "filesystem" | "rag" | "gaius"
```

**2. `src/providers/index.ts`** — import and register:

```diff
+import { GaiusProvider } from "./gaius"

 const providers: Record<ProviderName, new () => Provider> = {
   supermemory: SupermemoryProvider,
   ...
+  gaius: GaiusProvider,
 }
```

Run it:

```bash
export GAIUS_BIN=/path/to/gaius/.venv/bin/gaius   # or leave unset if `gaius` is on PATH
bun run src/index.ts run -p gaius -b longmemeval -j sonnet-4 -r gaius-lme-1
bun run src/index.ts status -r gaius-lme-1
```

## How it is wired

memorybench is TypeScript; gaius is a Python CLI with no HTTP surface. The
provider spawns `gaius memorybench serve` **once** and speaks newline-delimited
JSON over stdio for the whole run.

```
memorybench (TS)                    gaius (Python)
  GaiusProvider.search()  ──JSON──▶  gaius.memorybench_bridge
                          ◀─JSON──   └─ benchmarks/bench_longmemeval.rank_hybrid
                                        └─ _core.bm25_score / compute_entry_tfidf_score
```

Two deliberate choices, both about not lying with the numbers:

- **The child is kept hot.** A cold `gaius` invocation costs ~300ms of Python
  and model import. Billed per search that would report ~300ms for a ranking
  step that takes single-digit milliseconds, and it is not what production
  costs either — the real hook path runs behind a resident embed daemon.
- **The ranker is not reimplemented.** The bridge calls
  `bench_longmemeval.rank_hybrid`, which is itself built on the real
  `_core.bm25_score` / `compute_entry_tfidf_score` and the actual inject blend
  (0.3·tfidf + 0.7·bm25, then 0.4·keyword + 0.6·cosine with a 0.3 cosine floor).
  A local copy would drift the first time inject's blend changed, and the
  benchmark would quietly start measuring a lookalike.

Concurrency is pinned to `1`. The protocol has no request ids, so two in-flight
requests would interleave on the pipe; the provider enforces a sequential queue
rather than trusting the harness setting.

## What this measures — and what it does not

It measures gaius's **retrieval**, which is what memorybench's search phase
scores.

It does **not** run gaius's extraction pipeline. Benchmark sessions arrive as
raw conversation turns, while `gaius retire` mines Claude/Grok session JSONL.
Turns are chunked through the real `_chunk_text` and indexed directly, matching
the `turn` granularity gaius's published LongMemEval-S numbers use. A provider
that ran the real extractor would be a different measurement — higher
compression, lower raw recall — and the two must not be compared as if they were
the same thing.

`threshold` is accepted by the interface but not forwarded: gaius's hybrid blend
applies its own 0.3 cosine floor, and the composite it ranks on is not a 0–1
similarity, so a similarity cutoff would mean something different here than it
does for the vector-store providers.

## Protocol

`gaius memorybench serve` emits a readiness handshake, then one JSON response
per request line.

| op | request | response |
|---|---|---|
| — | *(handshake on start)* | `{ok, ready:true, protocol:1}` |
| `ingest` | `{op, containerTag, sessions[]}` | `{ok, documentIds[], units}` |
| `search` | `{op, containerTag, query, limit, mode?}` | `{ok, results[], tokens}` |
| `clear` | `{op, containerTag}` | `{ok}` |
| `stats` | `{op, containerTag}` | `{ok, units, embedded}` |

`mode` is `hybrid` (default) or `semantic`. `tokens` is the context cost of the
returned set — the MemScore axis. A malformed or unknown op returns
`{ok:false, error}` without killing the process, so one bad question cannot end
a 500-question run.
