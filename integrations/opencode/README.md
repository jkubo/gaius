# OpenCode Integration for Gaius

`gaius-memory.js` connects OpenCode's plugin hooks to the local `gaius-hook` and
`gaius opencode-scope` CLIs without writing raw memory notes into persisted
session history.

## Prerequisites

1. Install `gaius-memory` (`pip install gaius-memory`) so `gaius` and
   `gaius-hook` are on `PATH` (or set `GAIUS_BIN` / `GAIUS_HOOK_BIN`).
2. Configure `retire.exclude_dirs.opencode` and `opencode.memory_servers` in
   `~/.gaius/config.yaml`:

```yaml
retire:
  exclude_dirs:
    opencode: [~/scratch]  # empty list [] includes all folders

opencode:
  memory_servers:
    - "http://127.0.0.1:8000/v1"
    # Add any remote HTTPS model server you trust to receive memory context.
```

`opencode.memory_servers` is empty by default so memory never leaves your
machine unless you explicitly list an endpoint URL prefix.

## Smoke-test the hook adapter

```sh
gaius opencode-scope --servers
printf '%s' '{"hook_event_name":"UserPromptSubmit","session_id":"ses_0123456789abcdef0123456789","prompt":"queue retries"}' |
  gaius-hook UserPromptSubmit --harness opencode
```

To temporarily pause OpenCode injection without removing the plugin:

```sh
touch ~/.gaius/opencode-inject-disabled
```
