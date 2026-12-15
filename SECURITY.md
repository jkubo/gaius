# Security Policy

How to report a vulnerability in gaius and what response to expect. gaius is
local-first — it reads session logs and writes a corpus under `~/.gaius/` —
but it also ships an MCP server and hooks that run inside coding-agent
sessions, so file-handling, injection-surface, and prompt-content bugs are all
in scope.

## Reporting a vulnerability

Use GitHub private vulnerability reporting on this repository:

1. Go to the [Security tab](https://github.com/jkubo/gaius/security) of
   `jkubo/gaius`.
2. Click **Report a vulnerability**.
3. Include the affected version (`pip show gaius-memory`), reproduction
   steps, and your read on the impact.

Do **not** open a public issue or PR for a security report — that discloses
the bug before a fix exists.

## What to expect

Best-effort acknowledgment. This is a maintainer-run open-source project:
reports are read and triaged, and confirmed issues are fixed in the next
release, but there is no SLA on response or fix time. Please allow a
reasonable window before public disclosure; coordinated disclosure timing can
be discussed in the report thread.

## Supported versions

Only the latest release receives security fixes. There are no backports —
upgrade to the newest version to pick up a fix.

| Version | Supported |
|---------------|-----|
| latest release | yes |
| anything older | no |

## Handling local data

Treat session logs, the corpus, telemetry, backups and diagnostic exports
as private. New default corpus and telemetry files use owner-only modes
on POSIX. Review older files, custom paths and their parent directories.
Keep the optional rank worker on a private local socket. It holds a
readable copy of eligible facts in memory.

- A hook or MCP response can pass retrieved text to the host agent and
  its model provider. Inspect imported notes as untrusted input. Check
  current evidence before taking action. Review shell probes separately.
- Injection explanations omit task and fact text. Linked IDs, hashes,
  domain names and timing patterns can still reveal sensitive activity.
  Set `GAIUS_TRACE=0` to stop new explanations. Other telemetry continues.
  Trace cleanup runs on writes, so old files or backups can retain data.
- [Monitoring](docs/monitor.md) records aggregate history only with
  `--record`. Desktop alerts are optional. Inspect reports locally and
  remove identifying data before sharing them.
- For a private report, prefer a minimal synthetic session. Never attach
  live databases, logs, plugin settings or authentication material.
