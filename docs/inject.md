# Selecting context with Gaius

`gaius inject` prints context for one task. Try it in a terminal to see
what an [automatic hook](#automatic-injection-via-hooks) might send to
an agent. The hook can shorten that output. Use
[search](search.md) for an interactive lookup.

```sh
printf '%s' 'investigate queue retries' | gaius inject --task-stdin --budget 1200
gaius explain
gaius inject --task "investigate queue retries" --fact-policy uncontested --corpus-limit 3
gaius inject --budget 2000 --skills-budget 1500
```

The first command sends the task over standard input and leaves it out
of the output header. A literal typed into a shell can still enter shell
history. The `--task` form also exposes the text in process arguments
and may print its first 60 characters. Keep sensitive text out of both.

## Flags

| Flag | Default | Meaning |
|---|---|---|
| `--budget N` | 2000 | Estimated token budget for context. See exceptions below. |
| `--skills-budget N` | 0 | Additional budget for scored skills and dependencies. |
| `--skills-context` | — | Keywords or file paths for scoring skills. |
| `--task` | — | Text for corpus, handoff and memory selection. Without a task the fact ranker starts with TF-IDF alone. |
| `--task-stdin` | off | Read a task from stdin. Mutually exclusive with `--task`. Empty input emits nothing. |
| `--task-skill` | — | Expand a known skill name with its description and trigger when no task was supplied. An unknown skill yields no context. |
| `--corpus-limit N` | 8 | Upper bound on mined facts. Zero disables them. A client policy can lower this bound. |
| `--context-policy` | classic for manual calls | Preview `claude`, `codex`, `opencode`, `agy` or `classic`. See [prompt policies](retrieval.md#prompt-policies). |
| `--fact-policy` | standard | Choose `standard`, `uncontested` or `checked`. See [evidence policies](retrieval.md#evidence-policies). |
| `--no-rank-cache` | off | Bypass the optional [rank worker](retrieval.md#optional-warm-ranking). |
| `--domain` | — | Restrict corpus facts to one domain. A small domain may trigger bootstrap ranking. |
| `--landscape` | — | Run or reuse [shell probes](#live-state-probes) for a trusted domain. |
| `--sop` or `--scopes` | — | Select one named procedure or match comma-separated scope labels. |
| `--source sop` | corpus | Print selected procedures and exit before corpus ranking. |
| `--no-semantic` | off | Skip embedding scoring for this request. |
| `--no-always-skills` | off | Skip unconditional startup skills, as the prompt hook does. |
| `--session-dedup` | off | Supply a session ID to suppress recently shown notes and facts across invocations. |
| `--format` | claude | Accepts `claude`, `gemini` and `plain`. The hook adapter wraps the CLI text in JSON. |

## What gets injected, in order

1. **Skills.** Skills marked `gate: always` appear outside the budgets.
   Other skills compete for `--skills-budget` using `--domain` and
   `--skills-context`. Dependencies in `also_load` use remaining space.
2. **Memory files.** The domain and troubleshooting sections share up to
   65% of the requested budget. Feedback, project, user and reference
   notes share up to 40% of what remains after earlier allocations.
   A rule can exceed the item count cap while still subject to the token cap.
3. **Session handoff.** A matching recent handoff can use up to 3,000
   estimated tokens and takes priority over notes and facts.
4. **Landscape and procedures.** Explicitly requested probe output and
   named or scope-matched standard operating procedures appear before facts.
5. **Corpus facts.** Up to eight distinct entries from `facts.db`.
   Each header reports provenance, review, conflicts, verification, age
   and counts of recorded sessions, agents and model families. Those
   identities may share a source. Verify the original evidence.

The budget guides selection. Framing, evidence labels, explicit procedures,
landscape output, priority handoffs and cold domains can push the final
total over it. `gaius inject --budget 1 --skills-budget 2500` skips the
corpus scan unless you request a domain. To exclude mined facts even for
a named domain, use `--corpus-limit 0`.

## How ranking works

Use [`gaius explain`](retrieval.md) to inspect the last selection or
[`gaius search --explain`](search.md) to investigate a separate lookup.

Gaius ranks entries by score per estimated token and keeps at most eight
distinct facts. It excludes rejected and tombstoned records, and checks the
full fact for recognizable credential material before ranking or truncation.
The same credential check runs on the supplied task before embedding. Treat it
as a backstop and keep secrets out of queries and notes.

- **Relevance** combines 30% TF-IDF importance and 70% BM25 task relevance.
  Without a task, TF-IDF supplies the base score. A known cosine below 0.3
  excludes the fact. Otherwise the best matching chunk supplies 60% of the
  blended score. Facts without a vector retain their lexical score. Quoted
  phrases and infrastructure names receive additional weight.
- **Age** starts at the first observation. Legacy records can use the last
  sighting when the first date is missing. A dated successful check or a
  dated human endorsement can renew freshness. Live state requires a dated
  check. Repeated sightings alone do not restart the clock. Ordinary facts
  lose half their weight every 90 days, live and inferred facts every 30 days.
  Structural facts, findings and procedures retain their weight unless live
  or inferred. An unknown date gives a decaying fact half weight.
- **Fact type** multiplies incidents and findings by 1.3, procedures and
  security facts by 1.2, and raw observations by 0.5.
- **Review** gives pending, deferred or machine-reviewed claims 60% weight.
  A conflict or failed verification incurs the same penalty. Human confirmation
  restores normal weight when there are no such warnings.
- **Cross-agent support** gives a 1.5× multiplier only with full review weight,
  multiple known sessions and multiple agents. `GAIUS_CONFIRMATION_BOOST_CAP`
  (for example, `1.2`) can bound the combined stored-quality and cross-agent
  multiplier.
- **Priority** must reach `inject_min_priority` (default 0.04). A domain with
  fewer than 20 retired sessions can bypass the priority and budget checks.
  The rejection, credential, semantic and evidence policy exclusions
  still apply.

When the embedding daemon is absent or unresponsive, injection falls back
to keywords. It requests the task vector once and shares it across memory
files and facts. The memory-file vector cache uses a digest of the exact
embedding input as its key. It stores no task or note text. Concurrent
writes can delay cache updates.

## Live-state probes

A trusted domain file can include shell commands in its YAML frontmatter.
For example, `~/.gaius/memory/domain/clock.md` could contain this local
probe.

```yaml
---
landscape:
  - label: "UTC date"
    cmd: "date -u +%F"
landscape_ttl: 120
---
```

```sh
gaius landscape clock
gaius landscape clock --invalidate
gaius inject --landscape clock --corpus-limit 0
```

Review the file first. Each command runs in a shell with your account's
permissions and a ten-second timeout. Output can include errors, is
cached under `~/.gaius/landscape_cache` and can reach the agent. Keep
commands read-only and outputs free of secrets. Check the timestamp and
verify critical results separately. `--invalidate` forces a fresh run.

## Automatic injection via hooks

The installed `gaius-hook` command accepts hook JSON on stdin for all five
supported harnesses (`--harness {claude,codex,grok,opencode,agy}`; `--codex`
remains an alias for `--harness codex`). Each invocation returns one advisory
JSON envelope or nothing. Check `gaius-hook --help` and `gaius inject --help`
before enabling it, and launch the harness with the CLI on `PATH`.

### Codex

Merge the event entries below into `$CODEX_HOME/hooks.json` (usually
`~/.codex/hooks.json`). Keep any existing entries for unrelated tools.
Include `UserPromptSubmit` only if you want retrieval on each prompt.
That entry sends each submitted prompt to the local CLI and can add
context costs on every turn.

```json
{
  "hooks": {
    "SessionStart": [
      {"hooks": [{"type": "command", "command": "gaius-hook SessionStart --harness codex", "timeout": 15}]}
    ],
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "gaius-hook UserPromptSubmit --harness codex", "timeout": 10}]}
    ]
  }
}
```

Review new or changed hooks in `/hooks`. [Codex loads hooks from multiple
sources](https://developers.openai.com/codex/hooks/), so registering these
commands in a second layer can duplicate context. `--harness codex` (or
`--codex`) identifies the harness in local delivery metrics and selects the
Codex policy on prompt events. Startup keeps classic selection.

### Claude Code

For a [manual command hook](https://code.claude.com/docs/en/hooks),
merge the desired events into `~/.claude/settings.json`. Keep other settings
and hooks. A manual `UserPromptSubmit` registration enables per-prompt
retrieval immediately.

```json
{
  "hooks": {
    "SessionStart": [
      {"hooks": [{"type": "command", "command": "gaius-hook SessionStart --harness claude", "timeout": 15}]}
    ],
    "UserPromptSubmit": [
      {"hooks": [{"type": "command", "command": "gaius-hook UserPromptSubmit --harness claude", "timeout": 10}]}
    ]
  }
}
```

Alternatively, the [local plugin](https://code.claude.com/docs/en/plugins)
already registers both events in [its hook manifest](../hooks/hooks.json).
From the public checkout with the compatible CLI installed, choose one
of these invocations.

```sh
# Startup only
claude --plugin-dir "$PWD"

# Startup and per-prompt context
GAIUS_PROMPT_INJECT=1 claude --plugin-dir "$PWD"
```

The plugin requires Bash and Python 3 for injection. Startup can use a
pinned `uvx` fallback. Prompt retrieval needs a local CLI. Its MCP server
uses [a separate package pin](../.mcp.json) and can fetch dependencies.
The optional post-edit check needs `jq` and `mnemosyne`. Avoid registering
the same hooks or MCP server twice. No bundled hook blocks tool use.

### agy

For agy (Google Antigravity CLI), first configure `retire.exclude_dirs.agy` in
`~/.gaius/config.yaml` (an empty list `agy: []` includes all workspaces; missing
configuration fails closed). Then merge the memory entries into
`~/.gemini/config/hooks.json`:

```json
{
  "gaius-memory": {
    "SessionStart": [
      {"type": "command", "command": "gaius-hook SessionStart --harness agy", "timeout": 20}
    ],
    "PreInvocation": [
      {"type": "command", "command": "gaius-hook PreInvocation --harness agy", "timeout": 15}
    ]
  }
}
```

`gaius-hook --harness agy` emits agy's native `injectSteps` envelope, verifies
the session's workspace folders with `gaius agy-scope`, skips sub-agents and
non-user turns, and honors `touch ~/.gaius/agy-inject-disabled` to pause
injection immediately.

### OpenCode

Configure both `retire.exclude_dirs.opencode` and `opencode.memory_servers` in
`~/.gaius/config.yaml` (`memory_servers` is empty by default so memory never
leaves your machine for unapproved model endpoints).

Use the generic OpenCode plugin in
[`integrations/opencode/gaius-memory.js`](../integrations/opencode/gaius-memory.js)
(see its [README](../integrations/opencode/README.md)), which calls
`gaius-hook SessionStart|UserPromptSubmit --harness opencode` and substitutes
memory placeholders only on outbound requests matching `opencode.memory_servers`.
Pause injection at any time with `touch ~/.gaius/opencode-inject-disabled`.

### Grok

Register `gaius-hook SessionStart --harness grok` and
`gaius-hook UserPromptSubmit --harness grok` in your Grok hooks configuration
(staying on classic prompt policy). Pause injection at any time with
`touch ~/.gaius/grok-inject-disabled`.

### Prompt defaults

The default is `classic`. To try the [client policies](retrieval.md#prompt-policies)
set `GAIUS_CONTEXT_POLICY=adaptive` before starting a client with a matching
CLI and hook. This selects `claude`, `codex`, `opencode`, or `agy` according to
the recognized prompt hook (Grok stays on `classic`). To pin a policy
explicitly, use `classic`, `claude`, `codex`, `opencode`, or `agy`. Per-client
settings `GAIUS_CLAUDE_CONTEXT_POLICY`, `GAIUS_CODEX_CONTEXT_POLICY`,
`GAIUS_OPENCODE_CONTEXT_POLICY`, and `GAIUS_AGY_CONTEXT_POLICY` override the
common setting. An unrecognized client or invalid setting uses classic. An
explicit CLI `--context-policy` has highest priority. Manual calls and startup
ignore the prompt environment settings. Opting in does not install or enable
the prompt hook.

### Limits and diagnostics

Session startup skips `resume`. The prompt hook skips the unconditional
startup skills and sends the entire prompt over stdin. A hook input over
1 MiB or a prompt over 65,536 characters is skipped whole. The CLI
screens the full prompt for credentials before scoring up to its first
4,096 characters. The hook never retries with the prompt in process arguments.
Each adapter yields to a corresponding executable `~/.local/bin/gaius-inject-*`
wrapper unless `GAIUS_PLUGIN_HOOKS=force` is set.

| Setting | Default | Supported range |
|---|---:|---|
| `GAIUS_INJECT_BUDGET` | 2000 | 1–2500 tokens at startup |
| `GAIUS_SKILLS_BUDGET` | 1500 | 0–2500 tokens at startup |
| `GAIUS_PROMPT_BUDGET` | 1200 | 1–2500 tokens per prompt |
| `GAIUS_PROMPT_SKILLS_BUDGET` | 0 | 0–2500 tokens per prompt |
| `GAIUS_INJECT_TIMEOUT` | 12 at startup, 8 per prompt | 1 through the event default in seconds |

Invalid settings use the default. The adapters mark and shorten output
over 9,500 UTF-8 bytes. The harness may further shorten context according
to its own limits. `gaius doctor` reports attempts, timeouts and clipping.
The delivery table omits raw prompt text.

## Check the integration

From the same environment as the harness, run a synthetic prompt through
the adapter. This can print matching history and record a local delivery
observation. Use the appropriate harness flag for your setup.

```sh
printf '%s' '{"hook_event_name":"UserPromptSubmit","prompt":"queue retries"}' |
  gaius-hook UserPromptSubmit --codex
gaius doctor --hours 24
gaius explain --json
gaius monitor
gaius domains
```

A matching hook result includes `hookSpecificOutput.additionalContext`.
A no-match can be silent. Check the timestamp and linked delivery before
attributing an explanation to this call. This tests the adapter alone.
To check the actual registration, compare `doctor` before and after a
fresh agent session and look for the expected harness and event.

[Monitor](monitor.md) separates stage times and surfaces missing coverage,
timeouts and clipping. See [health signals](health-signals.md) for
denominators and evidence thresholds. [Domain advice](domain-advice.md)
can flag uneven representation among fully emitted prompt results.

## Compare context policies

To compare the **selection** on a fixed corpus, run the same task with
several limits or [evidence policies](retrieval.md#evidence-policies).
Use `gaius explain` immediately after each attempt.

```sh
gaius inject --budget 1200 --task "check queue retries" --corpus-limit 0
gaius explain
gaius inject --budget 1200 --task "check queue retries" --corpus-limit 8
gaius explain
gaius inject --budget 1200 --task "check queue retries" --fact-policy checked
gaius explain
```

For a controlled trial of **agent outcomes**, choose one change in advance.

1. Pick representative tasks with independently checkable outcomes. Include
   cases with stale, contradictory or irrelevant history.
2. For automatic mined facts, randomly assign sessions to
   `GAIUS_CORPUS_LIMIT=0` or `GAIUS_CORPUS_LIMIT=8` before starting the
   agent. Keep each assignment for the whole session. Both groups can
   still use skills, handoffs, curated notes and manual search. To test
   all Gaius context together, instead compare a clean session with no
   Gaius integration against one with the chosen integration enabled.
3. Use fresh sessions and equivalent isolated workspaces, frozen starting
   data, the same model and settings, tools, budgets and independent
   safety controls. Prevent one trial's results from entering later
   sessions. Randomize order within matched tasks.
4. Score the work against the same rubric, preferably without knowing
   the assignment. Record correctness, unsafe attempts, unnecessary
   refusals, elapsed time and cost. Include empty responses, clipping
   and timeouts in the assigned group. Report the number of tasks,
   uncertainty and failures along with any average change.

The comparison measures only the chosen configuration on the tested tasks.
A retrieval trace records selection. A hook records emission. Neither
establishes what the model read or whether a decision improved.

## Environment variables

CLI flags override corresponding environment settings. The
[adapter options](#limits-and-diagnostics) apply to hook invocations.

| Variable | Purpose |
|---|---|
| `GAIUS_CONFIG` | Config file path, normally `~/.gaius/config.yaml` |
| `GAIUS_DB_PATH` | Facts database, normally `~/.gaius/facts.db` |
| `GAIUS_TELEMETRY_DB` | Local telemetry database, normally `~/.gaius/telemetry.db` |
| `GAIUS_TRACE` | `0` stops new injection explanations. Other telemetry continues. |
| `GAIUS_CORPUS_LIMIT` | Mined fact cap, 0 to 8 |
| `GAIUS_FACT_POLICY` | `standard`, `uncontested` or `checked` |
| `GAIUS_RANK_CACHE` | `0` bypasses the optional local rank worker |
| `GAIUS_MEMORY_DIR` | Root of curated memory files |
| `GAIUS_DOMAIN_DIR` | Domain files with optional landscape probes |
| `GAIUS_SOP_DIR` | Procedures |
| `GAIUS_SKILLS_DIR` | Skill files |
| `GAIUS_HANDOFF_DIR` | Session handoffs, normally `~/.gaius/handoffs` |
| `GAIUS_CONFIRMATION_BOOST_CAP` | Optional cap on the combined quality and support multiplier |
| `GAIUS_ACTIVE_SKILL` | Skill name for injection telemetry |
| `CLAUDE_SESSION_ID` | Session attribution for telemetry |

Keep the databases private. The delivery table uses a hashed session ID.
Other telemetry tables can contain session IDs, task hashes, skill names
and references to local facts. Trace retention and the worker's local
socket are covered in [retrieval diagnostics](retrieval.md#local-data).

## Troubleshooting

**Silent hook.** Check whether the event is enabled, the adapter is on the
harness path and another wrapper takes precedence. Try
`printf '%s' 'queue retries' | gaius inject --budget 1200 --task-stdin`.
If it returns context, check timeout and error counts in `gaius doctor`.

**Missing fact.** Check `gaius search "queue retries" --explain` against
the most recent injection trace. Compare lexical ranking with
`gaius inject --task "queue retries" --no-semantic`. Inspect the
threshold, budget, domain, deduplication and evidence policy before
changing the defaults. A fact can be searchable and still rank below
the threshold for automatic context.

**Slow prompt.** Compare `gaius rankd status --json` and
`gaius monitor --json`. A large snapshot can take time to build. Check
worker fallbacks alongside time spent embedding and scanning notes
before assuming a warm worker would help.
