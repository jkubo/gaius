# Search what your agents did

`gaius actions` reads the local tool-call log. Use it to find where agents get stuck, and which
steps they keep rebuilding by hand.

```sh
gaius actions --search "worktree add"      # literal text, any case
gaius actions --failed                     # steps that fail more than average
gaius actions --repeated --days 30         # steps run in three or more sessions
gaius actions --call toolu_...             # one call in full, as recorded
```

Add `--tool`, `--session`, `--days` (default 7), `--limit` or `--json` to any view.

## What it needs

`gaius-observe` writes the log from three Claude Code hooks: `PreToolUse` (`pre`), `PostToolUse`
(`post`) and `PostToolUseFailure` (`fail`). Without the last one, a failed call leaves no result.

## How to read it

- **returned** means the harness handed a result back. It does not mean the work was right.
- **failed** means the harness reported a failure or a nonzero exit code.
- **unknown** means no result was recorded: the call was blocked, is still running, or is older
  than failure capture. It is never counted as a failure.

A step is one pipeline inside a shell command. Agents chain steps, so whole commands rarely
repeat. Throwaway scripts are named by what they touch, such as `python script (reads JSON)`.

`--failed` ranks steps by failures above the overall rate, so a common step does not lead just
because it is common. A chained command does not say which step failed, so each of its steps
counts. Every row names one failed call, and the next call of that step that returned in the
same session.

## Privacy

Arguments are redacted before they are stored and again before they are shown. Unknown
credential shapes can still get through, so treat the output as private. Result and error text is
never stored. A result leaves a hash; a failure leaves its exit code and a short error kind.
