# Gaius

**Keep up with the systems your AI agents build.**

An agent doubles the retry window on an email worker. A receipt is twenty
minutes late. Would you replay it? The right call changed with one line
of configuration.

**[Download the Quartz exercise](https://github.com/jkubo/gaius/releases/download/v0.5.0/quartz.html)**
and open `quartz.html` locally. It runs offline without installation. Compare
the two outcomes, see why a replay can send a duplicate, then try the
recall check again tomorrow. [How it works](https://github.com/jkubo/gaius/blob/v0.5.0/examples/quartz/README.md)

In your own repository, `gaius changes --review` finds committed settings
that differ from a supplied snapshot or whose previous values appear in
your session notes. Run `gaius practice` first for a blind check. Recall
the setting, make a decision and see the evidence. [Practice guide](https://github.com/jkubo/gaius/blob/v0.5.0/docs/changes.md)

Gaius extracts claims from session logs into a local SQLite database. You
can look up an old incident, inspect its evidence and correct it before
relying on it. Optional hooks send selected history to Claude Code or
Codex. The core works without a model API or background service.

**[Ask another session for a review](https://github.com/jkubo/gaius/blob/v0.5.0/docs/concord.md#7-session-messages).**
Use `gaius messages` to send a question between active Codex and Claude
Code sessions, wait for a reply and inspect the thread. Try the
[scripted exchange](https://github.com/jkubo/gaius/blob/v0.5.0/examples/messages/demo.py) in a temporary mailbox
with `python3 -I examples/messages/demo.py` from a source checkout.
No model or shared service is needed for the example.

**[Study questions that stay current](https://github.com/jkubo/gaius/blob/v0.5.0/docs/decks.md).**
Each card in a deck quotes the sentence its answer rests on. When the
text around it changes, `gaius deck check` flags the card. When the sentence
itself is gone, `gaius deck study` holds the card back. Try the
[starter deck](https://github.com/jkubo/gaius/blob/v0.5.0/examples/decks/gaius.json) about Gaius from a source checkout.

[Getting started](https://github.com/jkubo/gaius/blob/v0.5.0/docs/getting-started.md) · [Upgrade from 0.4](https://github.com/jkubo/gaius/blob/v0.5.0/docs/getting-started.md#upgrade-from-04) · [0.5 release notes](https://github.com/jkubo/gaius/blob/v0.5.0/docs/release-0.5.0.md) · [Changelog](https://github.com/jkubo/gaius/blob/v0.5.0/CHANGELOG.md) · [License](https://github.com/jkubo/gaius/blob/v0.5.0/LICENSE)

## Install

Use Python 3.11 or newer. The distribution is **`gaius-memory`**. The
command and Python import are both `gaius`. The bare PyPI project named
`gaius` is unrelated.

### Install from PyPI

Install **0.5.0** in a fresh environment and check the commands.

```sh
python3 -m venv ~/.venvs/gaius
. ~/.venvs/gaius/bin/activate
python -m pip install 'gaius-memory==0.5.0'
gaius changes --help
gaius practice --help
gaius messages --help
gaius deck --help
gaius monitor --help
gaius-hook --help
```

In a trusted Git checkout with a recent configuration change, try a
blind check first. Git supplies the answers. Add `--git-only` to skip
the local memory lookup.

```sh
gaius practice
gaius practice --report
gaius changes
```

### Install from source and try disposable examples

To run the examples, clone the release and install it in a separate
environment. The scripts use temporary homes and invented data.

```sh
git clone --depth 1 --branch v0.5.0 https://github.com/jkubo/gaius.git
cd gaius
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
python3 -I examples/changes/demo.py --practice
python3 -I examples/changes/demo.py --practice --git-only
python3 -I examples/messages/demo.py
```

The first two runs use the same commits. With memory, a note about the
old backup policy puts the restore question first. With Git alone, the
first question is about worker count. The last script sends a request
and reply between two simulated sessions in a temporary mailbox.

The [install guide](https://github.com/jkubo/gaius/blob/v0.5.0/docs/getting-started.md#install)
covers optional dependencies and checking which CLI your agent uses.

## Try it before enabling hooks

The [isolated walkthrough](https://github.com/jkubo/gaius/blob/v0.5.0/docs/getting-started.md#try-a-synthetic-session)
uses one invented session in a temporary home. See why a search can find
a fact while automatic selection leaves it out. No real logs are needed.

For your own sessions, run `gaius init` once and review the input paths
in `~/.gaius/config.yaml`. **Retiring sessions stores local summaries and
can make facts eligible for retrieval immediately.** The default scan can
also include Grok and Codex history. Read the
[scope and storage notes](https://github.com/jkubo/gaius/blob/v0.5.0/docs/getting-started.md#choose-which-sessions-to-import)
before importing.

```sh
gaius retire
gaius stats
gaius search "queue retries" --limit 5
gaius search "queue retries" --ranking rrf --diverse --explain
printf '%s' 'investigate queue retries' | gaius inject --task-stdin --budget 1200
gaius explain
```

- [Search](https://github.com/jkubo/gaius/blob/v0.5.0/docs/search.md) is a read-only lookup. Compare the default
  substring matching with BM25 or reciprocal rank fusion. `--diverse` reduces
  repetition. `--explain` describes this search.
- [Inject](https://github.com/jkubo/gaius/blob/v0.5.0/docs/inject.md) prints a proposed context bundle. It can include
  skills, curated notes, handoffs, procedures and up to eight mined facts.
  In a terminal, you can inspect the result before sharing it with an agent.
- [Explain](https://github.com/jkubo/gaius/blob/v0.5.0/docs/retrieval.md) reads a retained injection trace. Check the
  selected row IDs, score factors, exclusions and linked hook result.
  Use `gaius explain --json` for the timestamp. A skipped prompt may
  leave an earlier event as the latest one.
- [Review](https://github.com/jkubo/gaius/blob/v0.5.0/docs/review-lifecycle.md) distinguishes human endorsement, dated
  verification, conflicting claims, inferences and repeated observations.
  Rejecting a fact excludes it from future retrieval. Repetition alone
  does not restart the freshness clock.

For automatic context, start with [one startup hook](https://github.com/jkubo/gaius/blob/v0.5.0/docs/inject.md#automatic-injection-via-hooks).
Per-prompt retrieval adds latency and can consume model context on every
turn. The bundled Claude plugin leaves this off until you set
`GAIUS_PROMPT_INJECT=1`. Installing a manual prompt hook opts in directly.

## Measure what happens

```sh
gaius doctor --hours 24
gaius monitor
gaius domains
```

| Question | Where to look |
|---|---|
| Did a hook emit anything? | `doctor` reports observed attempts, empty responses, timeouts and clipping by harness. Missing observations leave delivery unknown. |
| Where did the time go? | [Monitor](https://github.com/jkubo/gaius/blob/v0.5.0/docs/monitor.md) compares hook timings with embedding, memory and corpus work. The [health guide](https://github.com/jkubo/gaius/blob/v0.5.0/docs/health-signals.md) explains sample sizes and thresholds. |
| Is the corpus organized usefully? | [`gaius domains`](https://github.com/jkubo/gaius/blob/v0.5.0/docs/domain-advice.md) suggests topics to split or route and flags uneven representation in emitted context. Recommendations leave routing unchanged. |
| Is repeated ranking expensive? | Try [`gaius rankd serve`](https://github.com/jkubo/gaius/blob/v0.5.0/docs/retrieval.md#optional-warm-ranking) on a POSIX host. It holds a screened corpus snapshot in RAM. Compare tail latency, fallback rates and memory use before keeping it. |

`gaius monitor` takes a fresh sample. For trend history, explicitly run
`gaius monitor --record` on an hourly schedule. Read it with
`gaius monitor --latest` or `gaius monitor --history 24 --json`. At most
one sample per UTC hour is kept for up to 35 days.

### Does it help the agent?

Hook output tells you what the adapter emitted. It cannot show whether the
model used the evidence or the work improved. The synthetic search check
in `monitor` tests a few known cases. The public distribution contains
no benchmark suite establishing an improvement in agent outcomes.

To test **automatic mined facts**, randomly assign fresh sessions to
`GAIUS_CORPUS_LIMIT=0` or `GAIUS_CORPUS_LIMIT=8`. Keep the task set,
model, corpus snapshot, tool access, other context and safety controls
fixed. Use independent checks for correctness and unsafe attempts. Include
misses, latency and cost in the comparison. Zero still permits curated
memory, skills and manual searches. For a trial of the **whole integration**,
also vary access to those Gaius channels as a group. See the
[trial notes](https://github.com/jkubo/gaius/blob/v0.5.0/docs/inject.md#compare-context-policies).

## Data and trust

- Session logs, summaries, fact text, local telemetry and backups can
  contain sensitive data. Credential screening is a backstop. Keep secrets
  out of queries, notes and exported diagnostics.
- Retrieval traces omit prompt and fact text. Local IDs and hashes can
  still link events to sensitive records. `GAIUS_TRACE=0` stops new
  explanations while other telemetry continues.
- A hook or MCP result can reach the agent's model provider. Treat mined
  notes as untrusted history. Review skills, handoffs and any
  [shell probes](https://github.com/jkubo/gaius/blob/v0.5.0/docs/inject.md#live-state-probes) before enabling them.
  The bundled hooks provide context. Blocking an action requires
  [separate enforcement](https://github.com/jkubo/gaius/blob/v0.5.0/docs/hard-gates.md).
- The optional semantic extra can download model files. The Claude plugin
  can fetch its pinned MCP package through `uvx`. Review
  [optional integrations](https://github.com/jkubo/gaius/blob/v0.5.0/docs/getting-started.md#optional-integrations)
  before using them on a restricted network.

## More guides

[Question decks](https://github.com/jkubo/gaius/blob/v0.5.0/docs/decks.md) · [Spaced review](https://github.com/jkubo/gaius/blob/v0.5.0/docs/quiz.md) · [Temporal knowledge graph](https://github.com/jkubo/gaius/blob/v0.5.0/docs/kg.md) ·
[Cross-session coordination](https://github.com/jkubo/gaius/blob/v0.5.0/docs/concord.md) · [Session format](https://github.com/jkubo/gaius/blob/v0.5.0/docs/session-jsonl-schema.md) ·
[Contributing](https://github.com/jkubo/gaius/blob/v0.5.0/CONTRIBUTING.md) · [Security](https://github.com/jkubo/gaius/blob/v0.5.0/SECURITY.md)

Run `gaius --help` for the command list. Gaius is licensed under
[Apache 2.0](https://github.com/jkubo/gaius/blob/v0.5.0/LICENSE).
