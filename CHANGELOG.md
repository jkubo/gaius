# Changelog

Gaius ships under the distribution name `gaius-memory`. This log follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## 0.6.1

See the [0.6.1 release notes](docs/release-0.6.1.md). 0.6.0 was never uploaded
to PyPI; 0.6.1 is the same code.

### Changed

- The author contact in the package metadata is a GitHub address that does not
  receive mail. A test keeps it that way.

## 0.6.0

See the [0.6.0 release notes](docs/release-0.6.0.md) for upgrade, verification
and rollback steps.

### Added

- **Five-harness parity (`claude`, `codex`, `grok`, `opencode`, `agy`)**:
  canonical harness list (`gaius/harness_names.py`) shared across extraction,
  telemetry, concord and hook observers.
- **OpenCode and agy session mining**: `gaius retire` auto-sweeps OpenCode
  (`gaius opencode-retire`) and agy / Google Antigravity CLI (`gaius agy-retire`)
  when `retire.exclude_dirs.{opencode,agy}` is configured, with persistent
  `left_out_sessions` tracking and `retire.exclude_models`.
- **Fail-closed scope commands**: `gaius opencode-scope` (including `--servers`
  for `opencode.memory_servers`) and `gaius agy-scope` check workspace and
  endpoint eligibility before hooks or plugins deliver memory.
- **Five-harness `gaius-hook` and `gaius init`**: `gaius-hook` supports
  `--harness {claude,codex,grok,opencode,agy}` (keeping `--codex` as an alias)
  and `PreInvocation` for agy's native `injectSteps` envelope, sub-agent/turn
  filtering, scope checks, and per-harness kill-switch flags. Ships a generic
  OpenCode plugin in `integrations/opencode/`. `gaius init --backend` now
  accepts all five harnesses.
- **Opt-in adaptive prompt policies**: set `GAIUS_CONTEXT_POLICY=adaptive`
  (or `GAIUS_<HARNESS>_CONTEXT_POLICY`) for site/environment/workload matching,
  one current note per named control, and abstention on weak matches across
  Claude Code, Codex, OpenCode and agy. Classic retrieval stays the default.
- **Authority trust gate (`gaius/trust_gate.py`)**: facts claiming approval,
  authorization, allowlists, exemptions or operator permission are withheld
  from search and injection (and excluded from training) until confirmed by a
  human at a terminal (`gaius confirm`).
- **Tool-call diagnostics ([`gaius actions`](docs/actions.md))**: searches
  recorded tool calls, lists `--failed` and `--repeated` steps across harnesses
  (including agy `run_command`), and records failed tool calls up to 4,000
  characters of arguments via `PostToolUseFailure`.
- **Concord roster, tree and lead leases**: built-in roster readers for
  OpenCode v2 SQLite (`concord_opencode.py`) and agy presence locks
  (`concord_agy.py`), `gaius concord tree`, and `gaius concord lead` /
  `lead send` / `lead inbox`.

### Changed

- Re-anchored `README.md`, `docs/getting-started.md`, and `docs/inject.md` on
  Gaius's core offline ops memory lifecycle across five harnesses, moving
  `gaius deck`, `gaius practice`/`changes`, `gaius quiz`, and the Quartz
  exercise into an optional human-in-the-loop review section.
- `gaius retire` re-reads grown Codex, Grok, OpenCode and agy sessions
  incrementally, records `said_at` prompt timestamps for Grok/OpenCode, and
  excludes Codex commentary and guardian approval checks (`guardian_review`).
- Credential screening now catches passwords, API keys, bearer headers, and
  `curl -u` across Grok and Codex answers as well as Claude sessions.
- Codex roster liveness now also checks the session file's last write time so
  active sessions stay live past the day they were named.

## 0.5.0

See the [0.5 release notes](docs/release-0.5.0.md) for examples, upgrade and rollback steps.

### Added

- [`gaius deck`](docs/decks.md) studies a deck of multiple-choice questions and
  keeps it current. Each card quotes its source. `check` flags cards whose
  source moved, and `study` holds back any whose quoted sentence is gone. With a
  model command that you name, `update` repairs flagged cards and writes
  questions for new changelog releases. A second call must reach the marked
  answer from the source alone. The [starter deck](examples/decks/gaius.json)
  covers Gaius itself.

### Security

- `uv.lock` moves filelock, transformers, setuptools and opentelemetry-api to
  releases without their known vulnerabilities. This affects `uv sync` in a
  source checkout. An existing `pip` environment keeps its packages until you
  upgrade them.

## 0.4.0

See the [0.4 release notes](docs/release-0.4.0.md) for examples, upgrade and rollback steps.

### Added

- [`gaius changes` and `gaius practice`](docs/changes.md) connect Git changes
  to earlier mentions in local memory. Compare an optional resource snapshot,
  recall a setting and apply it to a decision. Delayed practice is recorded
  separately from fact review. The [Quartz incident](examples/quartz/README.md)
  runs offline. Practice accepts equivalent units. You can skip before
  submitting a value. Once submitted, the recall counts even if you skip
  the decision. Only a delayed check with both answers correct advances
  the box.
- [Session messages](docs/concord.md#7-session-messages) now support
  `gaius messages reply` and `thread` with local notification and read receipts.
  Both command names share the existing `gaius concord msg` mailbox. An optional
  `--require-bus` flag waits for a shared entry ID before delivering locally.
  An active session can use `wait` to check for a reply for up to five minutes
  without reading it or starting a background service.
  A live hook mapping keeps a Codex session addressable as its title ages.
  Try the [scripted exchange](examples/messages/demo.py) in a temporary mailbox.
  Send and reply reject text over 2,000 characters before delivery.

## 0.3.0

See [0.3 release notes](docs/release-0.3.0.md) for upgrade, verification and rollback steps.

### Added

- [`gaius search`](docs/search.md) opens the facts database read-only.
  CLI and MCP searches now share a result limit across direct and graph
  matches. Try BM25, reciprocal rank fusion, diversity or score explanations
  independently of automatic context.
- [`gaius explain`](docs/retrieval.md) shows retained injection decisions,
  including rank factors, evidence, exclusions and linked hook output.
  `gaius doctor` reports observed hook deliveries and corpus timing.
- [`gaius-hook`](docs/inject.md#automatic-injection-via-hooks) supports
  Codex and Claude Code startup and prompt events. The Claude plugin
  keeps per-prompt retrieval opt-in.
- [`gaius rankd`](docs/retrieval.md#optional-warm-ranking) optionally
  keeps a screened snapshot in RAM for repeated ranking on POSIX hosts.
  Direct ranking remains available when the worker is absent or stale.
- [`gaius monitor`](docs/monitor.md) checks retrieval and delivery, runs
  a synthetic search check and reports code growth. `--record` retains
  up to 35 days of hourly local samples. The [health guide](docs/health-signals.md)
  documents thresholds and the use of disjoint windows for sustained alerts.
- [`gaius domains`](docs/domain-advice.md) suggests topics to split or
  reroute and highlights uneven representation in emitted prompt context.
  It leaves the corpus and routing unchanged.

### Changed

- [Evidence labels](docs/review-lifecycle.md) separate repeated observations,
  session, agent and model diversity, conflicts, human review and dated
  verification. `gaius confirm --checked` records an independent check.
  Repeating a claim alone no longer renews its freshness.
- [Injection](docs/inject.md) accepts `--task-stdin`, shares query embedding
  work and skips unnecessary corpus scans. `--fact-policy` filters mined
  history by evidence. `--corpus-limit 0` leaves the other context channels
  available for [controlled comparisons](docs/inject.md#compare-context-policies).
- The README links to an [isolated walkthrough](docs/getting-started.md#try-a-synthetic-session)
  in place of benchmark instructions that depended on unpublished files.

### Security and privacy

- Gaius screens accepted task input before truncation or embedding and
  checks complete candidate facts before returning excerpts. The new prompt adapter uses
  stdin and suppresses the task in the injection header.
- New traces omit prompt and fact text. Local IDs and hashes can still link
  events to sensitive records. `GAIUS_TRACE=0` disables new explanation traces.
- Local telemetry and rank-worker sockets enforce private permissions and
  ignore symlinked or non-regular files.

## 0.2.0

- Human-only `gaius confirm` / `reject` enforcement (`require_human`).
- Credential filter on `inject`, `search`, and `promote`.
- Leitner spaced-repetition review loop (`gaius quiz`).
- Context spin (`gaius spin`) and baton handoff library.

## 0.1.2

- Externalized leak-gate patterns and publish-boundary hardening.

## 0.1.1

- Docs overhaul, canonical Apache 2.0 license, `gaius init --backend --yes`,
  and pinned `mcp<2` (later lifted to `<3` once MCP 2 compatibility landed).

## 0.1.0

- Initial public release of `gaius-memory` on PyPI and Claude Code plugin.
