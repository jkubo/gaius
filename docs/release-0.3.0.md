# Gaius 0.3.0 release notes

This release adds ways to inspect what Gaius selected, reduce work on
repeated queries and measure when automatic context needs attention.
Existing ranking defaults are preserved. The local ranking service,
periodic recording and alternative search modes are optional.

## What changed

- **Understand a selection.** Run `gaius explain --json` after injection.
  It reports lexical and semantic contributions, review and freshness
  multipliers, exclusions, token cost and linked hook status where available.
  `gaius doctor` summarizes recent delivery and evidence coverage.
- **Separate corroboration from verification.** Facts distinguish recorded
  sessions, agents, model families, contradictions, human endorsement and
  a dated check. Repeated observations alone cannot renew a stale claim.
- **Choose how much history to inject.** The new `--fact-policy` setting
  can exclude conflicts and failed checks or require dated confirmation.
  Use `--corpus-limit 0` to keep curated context available during a control
  run. Check local coverage first. Strict verification can return no facts.
- **Compare searches.** `gaius search` and MCP support optional BM25,
  reciprocal rank fusion and diversity. A single result budget covers
  direct and graph results. Search explanations omit task and fact text.
- **Reuse work locally.** `gaius rankd serve` maintains an optional read-only
  corpus snapshot on POSIX systems. The client rechecks selected facts.
  Database changes invalidate the snapshot. Slow or unavailable workers
  fall back to direct ranking. Allow memory for the whole corpus.
- **Monitor changes.** `gaius monitor` reports latency by stage, source
  growth, a synthetic search check and evidence coverage. Recording
  a history is explicit. `gaius domains` suggests topic splits and possible
  imbalances. It leaves notes, domain membership and ranking weights intact.
- **Connect Codex and Claude Code.** The `gaius-hook` entry point accepts
  structured startup and prompt events. The plugin keeps prompt injection
  opt-in. Long input is screened before truncation, and a failed child
  invocation cannot emit partial retrieved context.

## Upgrade from 0.2.0

Back up your Gaius data using a consistent SQLite backup. Use a new virtual
environment for initial testing. Install the CLI and optional extras from
the same revision, then restart long-lived MCP clients and any rank worker.
Avoid duplicate registrations if switching from a standalone hook to the
plugin. See [installation](getting-started.md) and [hook setup](inject.md).

```sh
python -m pip install --upgrade 'gaius-memory==0.3.0'
gaius doctor --hours 24 --json
gaius search "queue retention" --no-semantic
gaius monitor --json
gaius domains --json
```

Read-only commands can report unavailable fields before the first normal
database initialization. Existing records without a dated check remain
unverified. Injection explanations are recorded locally by default.
`GAIUS_TRACE=0` disables new explanation records. The separate monitor
history requires `--record`. Review [data handling](../SECURITY.md) before
sharing diagnostic output.

## Rollback

Disable any new timer, stop the rank worker and remove new hook registrations
before returning to your previous environment. Restore the matching plugin
and CLI together. Preserve database backups and newer observations. Test
the previous build on a copy before restoring any database.

## Limits

The new checks measure retrieval and hook emission. They cannot determine
whether a model used a result correctly. Alternative rankers may be slower
and can trade recall for less repetition. Compare them with representative
questions and independently checked answers before changing your defaults.
