# Gaius 0.6.0

**Five-harness parity (Claude Code, Codex, Grok, OpenCode, agy), adaptive
prompt policies, authority trust gate, and tool-call diagnostics.**

0.6.0 unifies the local memory engine across all five supported coding
harnesses, ships clean OSS hook adapters for OpenCode and agy alongside Claude
Code, Codex, and Grok, hardens retrieval against memory laundering, and
re-anchors the documentation on Gaius's core role as an offline ops memory
lifecycle manager.

## Highlights

### Five-harness parity (`claude`, `codex`, `grok`, `opencode`, `agy`)
- **OpenCode & agy session extraction**: `gaius retire` now auto-sweeps
  OpenCode (`gaius opencode-retire`) and agy / Google Antigravity CLI
  (`gaius agy-retire`) once `retire.exclude_dirs.{opencode,agy}` is configured.
  Supports `retire.exclude_models` and persistent `left_out_sessions`
  exclusions.
- **Fail-closed scope checks**: `gaius opencode-scope` (including `--servers`
  for `opencode.memory_servers`) and `gaius agy-scope` let hooks and plugins
  verify workspace and endpoint eligibility before sending memory.
- **Unified OSS `gaius-hook` adapter**: `gaius-hook` now accepts
  `--harness {claude,codex,grok,opencode,agy}` (keeping `--codex` as an alias)
  plus `PreInvocation` for agy's native `injectSteps` envelope, sub-agent and
  non-user turn filtering, and per-harness kill-switch flags. A generic
  [OpenCode plugin](../integrations/opencode/README.md) ships under
  `integrations/opencode/`.
- **`gaius init --backend`**: now supports all five harnesses (`claude`,
  `codex`, `grok`, `opencode`, `agy`) plus legacy `gemini` and `vllm`.
- **Grown sessions and noise filtering**: `gaius retire` re-reads grown Codex,
  Grok, OpenCode, and agy sessions incrementally, skips Codex commentary and
  guardian approval checks, expands credential detection, and records prompt
  timestamps (`said_at`).
- **Concord roster and mail**: built-in roster readers for OpenCode v2 SQLite
  (`concord_opencode.py`) and agy presence locks (`concord_agy.py`), live
  Codex session-file freshness, plus `gaius concord tree` and
  `gaius concord lead` for session-graph coordination.

### Retrieval quality, safety, and diagnostics
- **Opt-in adaptive prompt policies**: set `GAIUS_CONTEXT_POLICY=adaptive` (or
  `GAIUS_<HARNESS>_CONTEXT_POLICY`) for site/environment/workload matching,
  one-note-per-control selection, and abstention on weak matches across Claude
  Code, Codex, OpenCode, and agy. Classic retrieval remains the default.
- **Authority trust gate (`trust_gate.py`)**: facts claiming approval,
  authorization, allowlists, exemptions, or operator permission are withheld
  from `search` and `inject` (and excluded from training) until confirmed by a
  human at a terminal (`gaius confirm`).
- **Tool-call diagnostics (`gaius actions`)**: inspect recorded tool calls,
  `--failed` commands, and `--repeated` steps across harnesses, including agy
  `run_command` calls.

## Upgrade from 0.5.0

Use Python 3.11 or newer. Pause active writers and back up `~/.gaius/` before
upgrading.

```sh
python -m pip install --upgrade 'gaius-memory==0.6.0'
# If you use MCP or semantic extras:
# python -m pip install --upgrade 'gaius-memory[mcp,semantic]==0.6.0'

gaius --help
gaius-hook --help
gaius stats          # applies additive schema migrations (authority_claim, harness columns)
gaius doctor --json
```

Restart long-running MCP servers, `gaius rankd`, and agent sessions after
upgrading. Existing `gaius deck`, `gaius changes`, `gaius practice`, and
`gaius messages` workflows from `0.4.0` and `0.5.0` remain unchanged.

## Verify 5-harness hooks

```sh
# Claude Code / Codex / Grok
printf '%s' '{"hook_event_name":"UserPromptSubmit","prompt":"queue retries"}' |
  gaius-hook UserPromptSubmit --harness codex

# agy (requires retire.exclude_dirs.agy in ~/.gaius/config.yaml)
printf '%s' '{"conversationId":"11111111-2222-4333-8444-555555555555","cwd":"/tmp","lastUserInput":"queue retries"}' |
  gaius-hook PreInvocation --harness agy

# OpenCode (requires retire.exclude_dirs.opencode in ~/.gaius/config.yaml)
gaius opencode-scope --servers
```

## Rollback

To restore `classic` prompt selection immediately:

```sh
unset GAIUS_CLAUDE_CONTEXT_POLICY GAIUS_CODEX_CONTEXT_POLICY GAIUS_OPENCODE_CONTEXT_POLICY GAIUS_AGY_CONTEXT_POLICY
export GAIUS_CONTEXT_POLICY=classic
```

To revert the package itself, reinstall `gaius-memory==0.5.0` with the same
extras and restore matching plugin/hook versions. Additive columns in
`facts.db` and `telemetry.db` remain backward-compatible.
