# Gaius 0.4.0

**Keep up with the systems your AI agents build.**

An agent doubles a worker's retry window from 15 minutes to 30. A receipt
is now 20 minutes late. Should you replay the job? The answer depends on
whether the original job can still deliver.

[Download the Quartz exercise](https://github.com/jkubo/gaius/releases/download/v0.4.0/quartz.html)
and open `quartz.html` in a browser. The exercise runs offline. Try a
decision, compare what each revision would do, and return tomorrow to
check your recall. The [example source](../examples/quartz/README.md)
explains which parts come from Git and Gaius and which are simulated.

## Practice on your own repository

From a trusted Git checkout, try these commands in order. By default
they compare the last commit with its first parent.

```sh
gaius practice
gaius practice --report
gaius changes
```

- `practice` asks for a committed setting and a decision that depends
  on it. Press Enter before giving a value to skip. Once submitted, your
  recall counts even if you leave the decision unanswered. Only a delayed
  check with both answers correct advances the box.
- `practice --report` shows attempts, misses, progress and the next due
  time. Practice history stays separate from the facts database.
- `changes` reports supported settings in YAML and JSON. A previous value
  in a local note can explain why an old assumption feels familiar.
  Use `--review` with a facts database or a supplied `--observed` snapshot
  to narrow the report. Use `--git-only` to skip local facts.

A commit describes intended configuration. Verify the live system before
acting. See the [practice guide](changes.md) for supported settings, the
disposable example and the limits of matching notes.

## Ask another session for a review

`gaius messages sessions` lists the available sessions. Send a request,
use `reply` to address the original sender and inspect the exchange with
`thread`. An active session can `wait` up to five minutes for unread mail.
Reading the thread or waiting for a reply leaves the read receipt unchanged.
Idle terminals still need a prompt to act.

The existing `gaius concord msg` interface shares this mailbox. Send and
reply now reject text longer than 2,000 characters. For long reviews, send
a summary and a path both sessions can read. Codex identity can depend on
an external hook. See [session setup](concord.md#7-session-messages) and
the [scripted exchange](../examples/messages/demo.py).

## Upgrade from 0.3.0

Use Python 3.11 or newer. Keep your existing config and the extras you
use. Back up local Gaius data before upgrading. In the environment used
by your agent, run

```sh
python -m pip install --upgrade 'gaius-memory==0.4.0'
gaius changes --help
gaius practice --help
gaius messages --help
```

If you use MCP, install `gaius-memory[mcp]==0.4.0` in that environment.
Restart long-running clients and rank workers. For a fresh environment or
an upgrade from 0.2, see [getting started](getting-started.md).

## Rollback

Stop active writers and return to the previous environment or reinstall
`gaius-memory==0.3.0` with the same extras. Restore matching plugin and
hook versions. Preserve your local data, including the separate practice
history, in case you upgrade again.
