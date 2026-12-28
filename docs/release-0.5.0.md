# Gaius 0.5.0

**Study questions that keep up with their sources.**

You wrote a question deck about your deploy runbook in spring. The
runbook has changed since. Which answers are now wrong?

`gaius deck` ties each card to the sentence its answer rests on, in a
file or a Gaius fact. When the text around that sentence changes, the
card is flagged. When the sentence is gone, the card is held back from
study until someone repairs it.

## Try the starter deck

From a source checkout of this release, run

```sh
gaius deck check examples/decks/gaius.json --root .
gaius deck study examples/decks/gaius.json --root .
```

- `check` lists cards whose source moved and changelog releases without
  questions. It exits with 1 when there is work, so it fits in CI or a
  timer.
- `study` asks the cards you need most. After each answer it shows why
  every choice is right or wrong, with the quoted sentence. It needs a
  person at a terminal.
- `keep` clears a flag after you read the changed text yourself.

Checking and studying never call a model.

## Let a model repair a deck

`gaius deck update` sends flagged cards and new releases to a model
command that you name. There is no default. It shows what it would
change unless you pass `--apply`.

The model can't edit a question. Its quote must be in the source word for
word, and a second call must reach the marked answer without being told
which one it is. These checks catch an unsupported answer. They can't tell
you that the source itself is wrong. Read new cards as you would any other
change to your documents. See the [deck guide](decks.md) for the format,
the model command and what leaves your machine.

Study progress is stored in `~/.gaius/decks.sqlite3`. Decks never write to
the facts database.

## Upgrade from 0.4.0

Use Python 3.11 or newer. Keep your existing config and the extras you
use. Back up local Gaius data before upgrading. In the environment used
by your agent, run

```sh
python -m pip install --upgrade 'gaius-memory==0.5.0'
gaius deck --help
```

If you use MCP, install `gaius-memory[mcp]==0.5.0` in that environment.
Restart long-running clients and rank workers. For a fresh environment or
an upgrade from an older version, see [getting started](getting-started.md).

## Rollback

Stop active writers and return to the previous environment or reinstall
`gaius-memory==0.4.0` with the same extras. Restore matching plugin and
hook versions. Your decks and study progress stay on disk and are unused
by 0.4.0.
