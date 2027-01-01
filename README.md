# Gaius

**Local ops memory lifecycle manager for AI coding agents.**

[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](LICENSE)
[![PyPI](https://img.shields.io/pypi/v/gaius-memory)](https://pypi.org/project/gaius-memory/)
[![GitHub](https://img.shields.io/badge/source-github-black)](https://github.com/jkubo/gaius)

Gaius extracts operational claims from your coding-agent sessions into one local
SQLite database (`facts.db`), screens them with an authority trust gate and
credential filter, ranks relevant context back into new sessions, and
coordinates parallel agents on the same machine. It supports **five harnesses**:
**Claude Code**, **Codex**, **Grok**, **OpenCode**, and **agy** (Google
Antigravity CLI)—fully offline, with no cloud brain and no required API keys.

```sh
gaius retire                                      # scan sessions across configured harnesses
gaius search "queue retries" --ranking rrf        # hybrid BM25 + semantic lookup with evidence
printf '%s' 'investigate queue retries' | gaius inject --task-stdin --budget 1200
gaius explain                                     # inspect selection factors and exclusions
gaius concord status                              # claims, findings, roster and mail across sessions
```

[Getting started](docs/getting-started.md) · [0.6.0 release notes](docs/release-0.6.0.md) · [Hooks & injection](docs/inject.md) · [Coordination](docs/concord.md) · [Changelog](CHANGELOG.md) · [License](LICENSE)

## Why Gaius

Engineering sessions generate hard-won operational knowledge that disappears when
a window closes. Gaius captures and governs that memory across tools:

- **Offline local lifecycle**: `retire → facts.db → search / inject` runs on
  PyYAML and SQLite (optional `[semantic]` adds local `sqlite-vec` +
  `all-MiniLM-L6-v2` embeddings).
- **Five-harness parity**: one store, one scope model, one `gaius-hook` adapter
  and one `concord` roster across Claude Code, Codex, Grok, OpenCode and agy.
- **Evidence and trust boundaries**: `gaius confirm` is human-only at a terminal;
  unverified claims that assert approval, allowlists or exemptions are withheld
  by the authority trust gate until a person confirms them.
- **Inspectable retrieval**: `gaius explain`, `gaius doctor`, `gaius monitor`
  and `gaius actions` show what was emitted, what failed or repeated, and where
  latency went.
- **Cross-session coordination**: `gaius concord` and `gaius messages` prevent
  parallel sessions from colliding on the same repo or incident.

## Five-harness support

| Harness | Session retire | Folder & model scope | `gaius-hook` injection | Adaptive prompt policy | Concord roster & mail |
|---|---|---|---|---|---|
| **Claude Code** (`claude`) | `gaius retire` | `sessions_dir` | `SessionStart` / `UserPromptSubmit` + plugin | `claude` | Built-in PID roster, mail, `msg wait` |
| **Codex** (`codex`) | `gaius retire` / `codex-retire` | `sessions_dir` | `SessionStart` / `UserPromptSubmit` (`--harness codex`) | `codex` | Config index + live PID map, mail, `--wake` |
| **Grok** (`grok`) | `gaius retire` / `grok-retire` | Optional `retire.exclude_dirs.grok` | `SessionStart` / `UserPromptSubmit` (`--harness grok`) | `classic` | Built-in PID roster, mail |
| **OpenCode** (`opencode`) | `gaius retire` / `opencode-retire` | Required `retire.exclude_dirs.opencode`, `exclude_models`, `memory_servers` | `SessionStart` / `UserPromptSubmit` (`--harness opencode`) + [plugin](integrations/opencode/README.md) | `opencode` | Built-in SQLite v2 roster, mail, `--wake` |
| **agy** (`agy`) | `gaius retire` / `agy-retire` | Required `retire.exclude_dirs.agy`, `exclude_models` | `SessionStart` / `PreInvocation` (`--harness agy`, native `injectSteps`) | `agy` | Built-in presence-lock roster, mail |

Legacy Gemini CLI sessions (`~/.gemini/tmp`) remain readable via `gaius harvest`.

## Install

Use Python 3.11 or newer. The PyPI distribution is **`gaius-memory`**; both the
CLI command and Python import are `gaius`. The unrelated bare PyPI project named
`gaius` is not this tool.

### From PyPI

```sh
python3 -m venv ~/.venvs/gaius
. ~/.venvs/gaius/bin/activate
python -m pip install 'gaius-memory==0.6.0'
# Optional extras:
# python -m pip install 'gaius-memory[semantic,mcp]==0.6.0'

gaius --help
gaius-hook --help
```

### Claude Code plugin

```sh
/plugin marketplace add jkubo/claude-plugins
/plugin install gaius@jkubo-tools
/reload-plugins
```

The plugin wires the `gaius` skill, startup context hook, optional per-prompt
hook (`GAIUS_PROMPT_INJECT=1`, off by default), post-edit health check, and MCP
server. Run `gaius init` once afterward to configure your local corpus.

### From source

```sh
git clone --depth 1 --branch v0.6.0 https://github.com/jkubo/gaius.git
cd gaius
python3 -m venv .venv
. .venv/bin/activate
python -m pip install .
```

See the [install and upgrade guide](docs/getting-started.md#install) for
optional dependencies, upgrading from `0.5.0`, and checking which CLI your
harness invokes.

## Try it before enabling hooks

Start with the [isolated synthetic walkthrough](docs/getting-started.md#try-a-synthetic-session)
in a temporary `HOME`—no real session logs required.

For your own sessions, initialize config for your primary harness and review
`~/.gaius/config.yaml` before importing:

```sh
gaius init --backend claude --yes     # also: codex, grok, opencode, agy
gaius retire
gaius stats
gaius search "queue retries" --limit 5
gaius search "queue retries" --ranking rrf --diverse --explain
printf '%s' 'investigate queue retries' | gaius inject --task-stdin --budget 1200
gaius explain
```

- [Search](docs/search.md) is read-only. Compare default substring matching
  with BM25 or reciprocal rank fusion (`--ranking rrf`), `--diverse`, and
  `--explain`.
- [Inject](docs/inject.md) builds a budgeted bundle of skills, curated notes,
  handoffs, procedures, live-state probes, and up to eight mined facts.
- [Explain](docs/retrieval.md) reads the retained injection trace (selected
  IDs, score factors, exclusions, and linked hook delivery).
- [Review & trust gate](docs/review-lifecycle.md) separates human confirmation,
  dated verification, conflicts, inferences, and repeated sightings. Facts that
  claim approval, allowlisting, exemptions, or operator permission are withheld
  from search and injection until confirmed by a person at a terminal
  (`gaius confirm`).

### Automatic injection and adaptive prompt policy

Wire startup hooks first via `gaius-hook`—see per-harness setup for
[Claude Code](docs/inject.md#claude-code), [Codex](docs/inject.md#codex),
[Grok](docs/inject.md#grok), [OpenCode](docs/inject.md#opencode) (with the
[OpenCode plugin](integrations/opencode/README.md)), and
[agy](docs/inject.md#agy).

Classic retrieval remains the default. Set `GAIUS_CONTEXT_POLICY=adaptive` (or
per-harness `GAIUS_<HARNESS>_CONTEXT_POLICY`) to opt into scope matching,
control-slot selection, and abstention on weak matches for Claude Code, Codex,
OpenCode, and agy. Set `GAIUS_CONTEXT_POLICY=classic` to roll back immediately.

## Cross-session coordination and messaging

When multiple agents work on one repository or incident in parallel,
[`gaius concord`](docs/concord.md) keeps them from colliding using one local
SQLite sidecar (`~/.gaius/concord.db`):

```sh
gaius concord status
gaius concord roster
gaius concord claim subsystem:db --note "schema migration"
gaius concord finding add --summary "replica lag causes timeouts" --severity major
gaius concord tree
gaius messages send <session-id> "please check the migration lock"
gaius messages wait --reply-to <msg-id> --timeout 60
```

- **Advisory claims** hold atomic TTL + PID-liveness leases on shared resources.
- **Findings** track open discoveries through adversarial review (`open → reviewing → confirmed/refuted`).
- **Task pool, leads and tree** coordinate shared worklists, time-bounded
  session-graph leases (`gaius concord lead`), and live hierarchy views
  (`gaius concord tree`).
- **Session messaging** (`gaius messages` / `gaius concord msg`) supports direct
  replies, thread inspection, delivery/read receipts, and bounded waits. Try the
  disposable two-session demo with `python3 -I examples/messages/demo.py` from a
  source checkout.

## Measure what happens

```sh
gaius doctor --hours 24
gaius monitor
gaius actions --failed
gaius domains
```

| Question | Where to look |
|---|---|
| Did a hook emit context or clip? | `gaius doctor` reports observed attempts, empty responses, timeouts and clipping by harness. |
| Where do agents fail or loop? | [`gaius actions`](docs/actions.md) searches recorded tool calls and surfaces `--failed` and `--repeated` steps across harnesses (including agy `run_command`). |
| Where did retrieval time go? | [`gaius monitor`](docs/monitor.md) compares hook, embedding, memory and corpus timings (`--record` keeps hourly samples up to 35 days). See [health signals](docs/health-signals.md). |
| Is the corpus well-organized? | [`gaius domains`](docs/domain-advice.md) suggests topic splits and flags uneven coverage without changing routing. |
| Is repeated ranking slow? | [`gaius rankd serve`](docs/retrieval.md#optional-warm-ranking) holds a screened corpus snapshot in RAM on POSIX hosts. |

### Evaluating whether context helps

Hook output proves emission, not downstream model utility. To measure automatic
mined facts cleanly, randomize fresh sessions between `GAIUS_CORPUS_LIMIT=0` and
`GAIUS_CORPUS_LIMIT=8` on fixed tasks with independent verification. See the
[comparison protocol](docs/inject.md#compare-context-policies).

## MCP server

Expose read and write memory tools directly inside MCP-capable harnesses:

```sh
python -m pip install 'gaius-memory[mcp]==0.6.0'
claude mcp add gaius -- "$(command -v gaius-mcp)"
```

Seven tools ship in the public package: `gaius_search`, `gaius_kg_query`,
`gaius_kg_timeline`, `gaius_stats`, `gaius_fact_add`, `gaius_prime_session`, and
`gaius_skill_recommend`.

## Human-in-the-loop review and operational drills (optional)

Gaius also includes optional human-only review tools built on top of your local
corpus and repository history. None of these are required to use the memory
engine:

- **Spaced fact calibration ([`gaius quiz`](docs/quiz.md))**: Leitner boxes
  over corpus facts—the interactive terminal path that writes
  `confidence_source='human'` (mutating calls refuse agent environments).
- **Source-linked question decks ([`gaius deck`](docs/decks.md))**: check and
  study caller-owned MCQ decks where every card quotes a source sentence and
  flags drift when docs or facts move. Try the
  [starter deck](examples/decks/gaius.json) from a source checkout.
- **Configuration-change review and practice ([`gaius changes` / `gaius practice`](docs/changes.md))**:
  diff committed config changes against local memory and run blind operational
  recall checks. Disposable checkout demos:
  `python3 -I examples/changes/demo.py --practice` and the standalone offline
  [Quartz exercise](examples/quartz/README.md).

## Data and trust

- Session logs, staged summaries, `facts.db`, `telemetry.db`, and backups can
  contain sensitive data. Keep `~/.gaius/` private. Credential screening is a
  backstop, not a substitute for keeping secrets out of prompts and notes.
- OpenCode and agy imports and hooks stay fail-closed until you configure
  `retire.exclude_dirs.{opencode,agy}`; OpenCode memory delivery is restricted
  to URL prefixes explicitly listed in `opencode.memory_servers` (empty by
  default).
- Mined notes are untrusted history. The authority trust gate withholds
  unconfirmed approval/exemption claims; blocking unsafe tool actions requires
  [separate enforcement](docs/hard-gates.md).
- Retrieval traces omit raw prompt and fact text (`GAIUS_TRACE=0` disables new
  traces). Review skills, handoffs, and [live-state probes](docs/inject.md#live-state-probes)
  before enabling them.

## More guides

[Getting started](docs/getting-started.md) · [Search](docs/search.md) · [Inject & hooks](docs/inject.md) · [Retrieval & explain](docs/retrieval.md) · [Review lifecycle](docs/review-lifecycle.md) · [Actions](docs/actions.md) · [Concord & messages](docs/concord.md) · [Temporal KG](docs/kg.md) · [Hard gates](docs/hard-gates.md) · [Spaced quiz](docs/quiz.md) · [Question decks](docs/decks.md) · [Config practice](docs/changes.md) · [Session schema](docs/session-jsonl-schema.md) · [Contributing](CONTRIBUTING.md) · [Security](SECURITY.md)

Run `gaius --help` for the full command list. Gaius is licensed under
[Apache 2.0](LICENSE).
