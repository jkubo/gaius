# Question decks that keep up with their sources

`gaius deck` quizzes you on a deck of multiple-choice questions and tells you
when an answer may be out of date. Each card quotes the sentence its answer
rests on. When that sentence leaves the source, the card is held back until
someone repairs it.

Checking and studying never call a model. Repairs and new questions need a
model command that you name.

## Try the starter deck

From a source checkout:

```sh
gaius deck check examples/decks/gaius.json --root .
gaius deck study examples/decks/gaius.json --root .
```

`study` asks up to 10 questions and favors the ones you missed or have not
seen. Change that with `--budget`. After each answer it shows why every choice
is right or wrong, and the quoted sentence. `study --report` prints your
progress without asking anything.

## Write a deck

A deck is one JSON file. Keep it next to the documents it covers.

```json
{
  "cards": [
    {
      "q": "How many times does the pump retry a failed start?",
      "topic": "retries",
      "choices": [
        {"t": "Three times", "ok": true, "why": "It alarms after the third."},
        {"t": "Seven times", "ok": false, "why": "It gives up well before that."},
        {"t": "Eleven times", "ok": false, "why": "It gives up well before that."},
        {"t": "Twenty times", "ok": false, "why": "It gives up well before that."}
      ],
      "prov": {
        "path": "guide.md",
        "quote": "The pump retries a failed start three times before it raises an alarm."
      }
    }
  ],
  "watch": [{"path": "CHANGELOG.md", "seen": "1.0.0"}]
}
```

- `prov.path` starts from the deck's own folder. Use `--root` to choose
  another folder. Files outside it are refused.
- `prov.quote` is at least 20 characters copied from the source. Line breaks
  don't matter.
- `prov.fact_ids` ties a card to facts in your Gaius database instead of a
  file. If one of them is rejected, `update` retires the card. The quote is
  optional here.
- The [card checks](quiz.md#card-decks) apply: four choices, one right answer,
  a reason for each, and a right answer that isn't given away by its length.

Your progress is stored by question text in `~/.gaius/decks.sqlite3`, apart
from the deck. Changing a question starts it again. A card whose answer
changed since you last saw it comes back as if you had missed it.

## See what needs attention

`gaius deck check` prints each flagged card and exits with 1 if there is any
work, so it can run in CI or a timer.

| Flag | Asked in study | What to do |
|---|---|---|
| The quoted sentence is no longer in the source | No | Repair or remove the card. |
| The source cannot be read | No | Point the card at the file's new place. |
| The fact behind it was rejected | No | `update --apply` retires the card. |
| The text around the quoted sentence changed | Yes | Read it, then run `gaius deck keep DECK ID`. |

The last flag needs a first `gaius deck update DECK --apply`, which records the
section around each quote. In Markdown that is the text between two headings.
In other files it is the block between two blank lines. `check` can't see a
change elsewhere in the source that makes an answer wrong.

## Let a model do the repairs

Name any command that reads a prompt on stdin and prints JSON. Gaius has no
default and sends nothing until you do. With Claude Code:

```sh
export GAIUS_DECK_MODEL='claude -p --restricted --strict-mcp-config --no-session-persistence --tools ""'
gaius deck update deck.json
gaius deck update deck.json --apply
```

Keep `--no-session-persistence`. Without it each prompt is saved as a session,
and `gaius retire` would later read your study cards as project history.

The first `update` calls the model and shows what it would change. `--apply`
runs it again and saves each accepted change as it goes. For every flagged card
the model may keep it, rewrite the choices or retire it. For each new release
in a watched changelog it may write up to three questions.

A change is accepted only if:

1. The question is the same as before. The model can't edit it.
2. The card passes the card checks.
3. Its quote is in the source, word for word.
4. A second call, given only the question, the shuffled choices and the source,
   picks the marked answer. To retire a card, that call must find no answer.

A refused change is tried up to three times. Then the card stays flagged and
`update` exits with 1. Retired cards move to the deck's `retired` list, and
their questions are not written again.

These checks catch an unsupported answer. They can't tell you that the source
itself is wrong, or that a question is worth asking. Read new cards as you
would any other change to your documents.

### Follow a changelog

`watch` lists changelogs with the newest release first. `seen` is the last one
the deck has handled. Leave it out to start from the newest release. Headings
need a version or date, and a heading marked unreleased is ignored. If a
release can't be handled, `seen` stays put and the next run tries again.

### Keep it current by itself

Run the update on a timer after your documents change.

```sh
cd ~/projects/pump && git pull --quiet && gaius deck update docs/deck.json --root . --apply
```

`--limit` caps how many cards and releases go to the model in one run. The
default is 20. Each can take several calls.

## What leaves your machine

The model command receives the card and the parts of its source that match it,
up to 24,000 characters a call. Text that looks like it holds a credential is
not sent, and that screen can miss some. Give the command no tools: the source
is marked as material to read, but a model can still be misled by text inside
it. The command starts in an empty folder.

Decks never write to the facts database.
