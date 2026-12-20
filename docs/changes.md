# Review and practice configuration changes

**Keep up with the systems your AI agents build.**

An agent shortens backup retention. Someone asks for a restore from 13 days
ago. Can the committed policy cover the request? What else would you check
before promising recovery?

## Try it with synthetic data

For a browser exercise, download [Quartz](https://github.com/jkubo/gaius/releases/download/v0.4.0/quartz.html)
and open the file locally. Decide whether to replay a late receipt. The
[builder](../examples/quartz/README.md) uses two real Git commits and
synthetic Gaius notes. The incident and delivery rules are simulated.

From the project root with Git, Python 3.11 or newer and PyYAML installed,
run the [example](../examples/changes/demo.py). Try the question before inspecting
the answer.

```sh
python examples/changes/demo.py --practice
python examples/changes/demo.py --practice --git-only
python examples/changes/demo.py
```

Each run creates two commits in a temporary repository and discards its
temporary home on exit. Git detects both a worker count change and a change
in backup retention. With `--git-only`, the first question follows file order.
With memory enabled, the example imports two synthetic session summaries
through `gaius retire`. An earlier backup note moves the restore question to
the front. The other note mentions the same duration for traces. There is no
note for the new value.

## Study a local repository

Use a repository you trust. These commands compare HEAD to its first parent.
Start with practice for a blind check. The changes command reveals answers.

```sh
gaius practice
gaius practice --report
gaius changes
gaius changes --review
```

For a larger review, use the same selection on each command. A lookback
compares the first-parent commit at or before the cutoff with the selected
head. Intermediate changes that were reverted disappear. For a repeatable
comparison, use the full commit IDs from `gaius changes --json` as `--base` and
`--head`.

```sh
gaius changes --since 30d --json
gaius changes --review --since 30d
gaius practice --since 30d --item 1
gaius practice --report --since 30d
```

Use `--repo` for another local Git checkout and repeat `--path` to select
literal files or directories. The working tree and index do not supply
answers. Item numbers come from the full scan and can change with the range.
Without `--item`, practice favors due and unseen items, then previous-value
mentions. If everything is waiting, you can still practice.

## What the evidence means

| Source | What Gaius can tell you |
| --- | --- |
| Git | Which supported settings differ between two commits, including the path, resource identity and both values. |
| Gaius | Which eligible facts mention a value near the setting and a scope name. Review state, dated verification status and existing conflicts come from the fact. First seen is the date Gaius saw it. |
| Supplied snapshot | Whether a value at the same API version, kind, namespace, resource name and field agrees with the chosen commit. The caller determines when and where the snapshot was collected. |

Supply a YAML or JSON object with `--observed` or read from stdin with
`--observed -`. For example, this compares a previously saved Kubernetes
object in the current directory.

```sh
gaius changes --observed ./snapshot.json --json
```

An absent or unidentified resource is unmatched. If the same resource and
field changed in multiple files, the observation is ambiguous. Narrow the
selection with `--path`. The review reports these counts even when it returns no
candidates. Neither command contacts a cluster.
A matching retention setting says nothing about the integrity of backups or
whether a restore will work. Check the active configuration, available
recovery points and a restore test.

`gaius changes --review` selects **review candidates**. A previous-value mention or a
disagreeing snapshot qualifies. A historical fact may be entirely accurate
for its time. Gaius does not infer intent, contradictions, rollout status or
what a person remembers. It never confirms, rejects or grades a fact.

## Matching and coverage

- Gaius compares modified regular `.yaml`, `.yml` and `.json` files. It skips
  additions, deletions, renames, symlinks and sensitive-looking paths.
  Hidden directories are excluded except for files directly under
  `.github/workflows/` or `.forgejo/workflows/`. Narrow the selection with
  `--path` if more than 512 files qualify. Files over 1 MiB, duplicate keys,
  YAML aliases, explicit tags and ambiguous document identities are unsupported.
- Empty YAML documents are ignored. The parser follows mapping keys, named
  objects in lists and distinct resources across documents. It skips unnamed
  lists, metadata, status and sensitive-looking subtrees. Supported quantities
  include durations (`1m30s`, `2w`), integer counts (`maxUnavailable`, replicas),
  CPU down to a millicore (`0.25`, `250m`) and binary or decimal sizes (`80Gi`,
  `1G`), including `storage.size`. Equivalent amounts compare equal.
- File coverage and field coverage differ. The `unsupported_values` count
  includes distinct addresses in compared files where a known field had a
  numeric-looking value outside the supported formats, such as `10%`.
  This count cannot capture every omission. Expressions, templates, defaults,
  arbitrary text and settings added or removed at one end are out of scope.
- Gaius streams eligible rows from an existing local facts database, including
  older schemas. It applies the Gaius lifecycle and credential filters and
  omits rows excluded from training. It does not cap retrieval at the first
  page of ranked search results. A missing database still permits a Git scan.
  Use `--git-only` to skip retrieval. Review needs memory or a snapshot.
- A named resource needs its own name in the note. A simple, unchanged S3
  bucket from a backup destination can also identify a backup setting. Gaius
  uses the bucket for matching only. Explicit namespaces and common workload
  kinds can rule out a different resource with the same name. For a namespace
  such as `prod`, a qualifier like “the staging checkout deployment” rules
  out that match. Source coordinates such as `web.yaml:97` supply no value.
  Unqualified
  notes may still refer to another cluster or repository. For unnamed files
  Gaius uses the file stem or a parent directory when the stem is generic.
  The match requires a short span with a scope, setting and related quantity.
  Duration mentions need units or an assignment to a key such as `retry_minutes`.
- Review treats mixed values and ambiguous matches separately. Mention matching
  is a heuristic. A negated sentence can still mention a value. Shared names,
  unrelated numbers or different wording can produce extra or missing matches.
  A result of zero means that these rules found no candidates.
- Output includes local paths, resource names, configuration values and fact
  IDs. Keep results private. Raw fact text, arbitrary config values and
  typed answers are excluded. These filters cannot guarantee redaction of
  every sensitive name or number.

## Practice history

Practice asks for the value and a decision that changes between revisions.
For example, if a rollout would leave two pods unavailable, would that
exceed the new budget? Check actual availability separately.

Answer in configuration units or familiar equivalents. For example,
`7d`, `7 days` and `1 week` are equal, as are `512Mi` and `0.5 GiB`.
For CPU, `500m` means `0.5 cores`. A number without units is accepted
for a count, CPU in cores or a field whose name supplies the unit.
Unrecognized formats prompt again without showing the answer.

Press Enter at the value prompt to skip without changing your history.
Once you submit a value, Gaius saves the recall result **before** showing
the decision question. Type `?` at either prompt to record a miss.

If you skip the decision with Enter or close the terminal, the recall
still counts and the wait restarts. A wrong value resets the box to zero.
A correct value alone keeps your current box. Neither earns a promotion
or reveals the answer. For example, if you enter `8d`, skip the decision
and immediately retry with the correct `7d`, that retry is practice and
the earlier miss stays in your history.

Only interactive practice writes `~/.gaius/practice.sqlite3`. Existing
preview users retain their earlier history file if present. A problem
is identified by the checkout root, file, resource, field and the two
normalized quantities. Subdirectories of a checkout share one history.
A different committed answer starts a fresh history. The log stores
timestamps, correctness for each response, delay eligibility and the
resulting Leitner box. `gaius practice --report` shows attempts, misses,
box and next due time without revealing the answer.

The first attempt is practice. Only a delayed check with both answers
correct advances the box. A miss resets it. The wait ranges from one day
at boxes 0 and 1 to 16 days at box 5. Gaius uses the local clock. If you
submit a new value for the same problem in another terminal, the earlier
terminal can no longer grade its decision.

Reading Git, scan results or outside help is invisible to this log.
Skip a value you looked up. A score on a repeated exercise alone cannot
establish operational competence.
