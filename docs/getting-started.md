# Getting started with Gaius

Try retrieval on a single synthetic session first. Then choose which
session logs to import, review the results and decide whether to enable
automatic context.

## Install

Use Python 3.11 or newer. The examples use a POSIX shell. The distribution on
[PyPI](https://pypi.org/project/gaius-memory/0.6.1/) is `gaius-memory`. Both
the Python import and the command are `gaius`.

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install 'gaius-memory==0.6.1'
python -m pip show gaius-memory
command -v gaius
command -v gaius-hook
gaius monitor --help
gaius inject --help
gaius actions --help
gaius concord --help
```

For a source installation, activate a fresh environment and install the
[versioned source](https://github.com/jkubo/gaius/tree/v0.6.1).

```sh
git clone --depth 1 --branch v0.6.1 https://github.com/jkubo/gaius.git
cd gaius
python -m pip install .
```

The core uses PyYAML and SQLite. The walkthrough needs no embedding
service, agent, plugin or API key.

## Upgrade from 0.5

Follow the [0.6.0 release notes](release-0.6.0.md#upgrade-from-050). Keep the
CLI, plugin and optional MCP registration on the same version. Existing prompt
hooks keep classic selection unless you opt into `GAIUS_CONTEXT_POLICY=adaptive`.

## Upgrade from 0.2

1. Pause import jobs and close other Gaius writers. Back up your config,
   corpus, staged data and telemetry privately. Include custom database
   locations. Use a SQLite-aware backup or copy the entire data directory
   with writers stopped so pending WAL changes stay with their databases.
2. In the environment your harness uses, run
   `python -m pip install --upgrade .` from the new checkout. Keep any
   extras you depend on, for example `python -m pip install --upgrade '.[mcp]'`.
   Keep your existing config. `gaius init` is for first setup.
3. Run `gaius doctor --json` to inspect versions and existing data.
   `doctor` and `search` leave the schema alone. `gaius stats` opens the
   facts database through normal initialization and applies pending schema
   updates. Older rows may have no recorded verification date.
4. Restart MCP and any rank worker after updates. Check `gaius-hook --help`
   and confirm that `gaius inject --help` lists `--task-stdin` in the
   environment inherited by your agent. Update plugin or hook registrations
   before enabling per-prompt retrieval. Keep only one adapter per event.
5. Compare a lookup you know with [its evidence](review-lifecycle.md) and
   [injection trace](retrieval.md). Recency and review changes can move or
   exclude old results. Prior delivery or verification history may be missing.

## Try a synthetic session

Run this in the activated core environment. A temporary home and a clean
environment keep the example separate from your normal history and
settings. Python removes the temporary directory on exit.

```sh
python - <<'PY'
import json, os, subprocess, tempfile
from pathlib import Path

with tempfile.TemporaryDirectory() as home:
    env = {"HOME": home, "PATH": os.environ["PATH"], "HF_HUB_OFFLINE": "1"}
    sessions = Path(home, "sessions")
    sessions.mkdir()
    entry = {
        "isCompactSummary": True,
        "uuid": "demo1234",
        "message": {"content": "2. Key Technical Concepts\n"
                    "- The quartz queue retries failed jobs for fifteen minutes "
                    "before moving them to the review queue."},
    }
    (sessions / "demo.jsonl").write_text(json.dumps(entry) + "\n")

    def run(*args):
        subprocess.run(["gaius", *args], cwd=home, env=env, check=True)

    run("--sessions-dir", str(sessions), "retire")
    run("search", "quartz queue", "--no-semantic")
    run("inject", "--task", "quartz queue retries", "--no-semantic")
    run("explain")
    run("inject", "--task", "quartz queue retries", "--no-semantic", "--domain", "quality")
PY
```

The search finds one unverified claim. With the default priority threshold,
the first injection abstains. Look for `low_priority=1` in `explain`. The
word “review” routes this synthetic fact to `quality`. Requesting that
small domain explicitly triggers [bootstrap ranking](inject.md#how-ranking-works)
and prints the claim. The example demonstrates a difference between
manual lookup and automatic selection. It measures neither retrieval
quality nor agent performance.

## Choose which sessions to import

Run `gaius init` once (or `gaius init --backend <name> --yes` non-interactively).
It writes `~/.gaius/config.yaml` and creates a memory directory with a `domain`
subdirectory. Supported `--backend` values are `claude`, `codex`, `grok`,
`opencode`, `agy`, plus legacy `gemini` and `vllm`, paired with the `default`
or `k8s` preset. The Claude option copies a skill to
`~/.claude/skills/gaius/SKILL.md` (back up local edits first). For `opencode`
and `agy`, `gaius init` writes a starter `retire.exclude_dirs` entry so you can
list private folders right away. Neither step enables automatic context.

Check the paths in `~/.gaius/config.yaml` before importing, including
`sessions_dir`, `extra_sessions_dir`, `memory_dir`, `domain_dir` and
`skills_dir`. Set `memory_dir` explicitly to scope curated
notes. Without it, Gaius can discover a Claude project memory directory.
The [default preset](../gaius/presets/default.yaml) and
[Kubernetes preset](../gaius/presets/k8s.yaml) show configuration options.

| Command | Inputs |
|---|---|
| `gaius retire` | Direct `*.jsonl` files in `sessions_dir`, a configured extra directory, plus local Grok, Codex, OpenCode and agy sessions if present |
| `gaius codex-retire` | Codex rollouts in `~/.codex/sessions` |
| `gaius grok-retire` | Grok sessions in `~/.grok/sessions` |
| `gaius opencode-retire` | OpenCode sessions in `~/.local/share/opencode/opencode.db` |
| `gaius agy-retire` | agy (Google Antigravity CLI) sessions in `~/.gemini/antigravity-cli` |
| `gaius harvest` | Legacy Gemini CLI sessions in `~/.gemini/tmp` (different program from agy; still read, gets nothing new) |

For Claude, point `sessions_dir` at the project directory that directly
contains its JSONL files. The default parent may contain only project
subdirectories. The main scan also checks Grok, Codex, OpenCode and agy when you use
`retire --format claude`. To confine a test to one file, use the isolated
example above. For another input format, see the
[session schema](session-jsonl-schema.md).

OpenCode is read only after you say which of its folders to leave out, in
`~/.gaius/config.yaml`. An empty list, `opencode: []`, means none. For Grok the list is
optional. A setting made later does not remove facts already stored.

```yaml
retire:
  exclude_dirs:
    opencode: [~/experiments]
    grok: [~/experiments]
```

The settings are checked at every import. If the file cannot be parsed, a key under `retire` is
unknown or there twice, a value is no list, or a folder does not exist, OpenCode and Grok are not
read, the other imports go on, and `gaius retire` ends with exit code 1 and one sentence that names
the mistake. Once it is corrected, the next import reads what waited. If only the list for OpenCode
is missing, Grok is still read.

A session that was left out once stays out, also when it moves to another folder. So do its
subagents and its forks. To read one after all, correct the setting, then delete its row from the
table `left_out_sessions` in `facts.db`. This memory is for OpenCode only: a Grok session is judged
by its folder each time. Each import prints how many sessions it left out.

The same list decides which OpenCode sessions a plugin may give memory and mail. `gaius opencode-scope`
says in one line whether these settings are clear, and with a session id whether that session is in
(exit code 0), left out (3), or nobody can say (4).

For agy (Google Antigravity CLI) the list is `agy:`, and decides about both facts (`gaius retire` /
`gaius agy-retire`, with the same `left_out_sessions` memory and `retire.exclude_models` filter as
OpenCode; a session whose folder or parent is not yet known is left out of that run only) and memory
(`gaius agy-scope --session -- FOLDER...`).
While the list is missing, agy waits and `gaius agy-scope` exits 4; an empty list leaves nothing out.

OpenCode can also run models on servers of others. The plugin must send memory only to your own
servers, and to those named here, which are none by default:

```yaml
opencode:
  memory_servers: ["https://api.example.com/v1"]
```

- Name the address, not the provider: a project can give any server any name. Everything below the
  address counts too.
- Whoever runs that server can read your memory: each prompt's notes and the text of the session.
- An address needs `https`, except on this machine, and holds no login. With a mistake in this list,
  no OpenCode session gets memory or mail, and `gaius opencode-scope` says why.
- `gaius opencode-scope --servers` prints the list for the plugin.

To keep the answers of some models out, name the models. This works for OpenCode and agy, and is
empty by default. Both settings belong under one `retire:` key:

```yaml
retire:
  exclude_dirs:
    opencode: [~/experiments]
  exclude_models: [small-model-7b]
```

- A name must equal the model's name as OpenCode stores it (`model_version` of a fact), in
  full and with the same capitals. A part of a name matches nothing.
- The provider does not matter: `small-model-7b` is left out whoever serves it. If the name
  itself has a prefix, as in `qwen/qwen3-coder`, the prefix belongs to it.
- The variant (`high`, `max`) does not matter either. A name with a suffix, such as
  `small-model-7b-free`, is another model.

Each import prints how many answers it left out per name; a 0 can mean a misspelled name.
Take a name out of the list and the next import reads its answers.

**Imports can make extracted claims immediately eligible for retrieval.**
Summaries and the corpus contain session-derived text. Keep
`~/.gaius/staged`, `~/.gaius/facts.db`, `~/.gaius/telemetry.db` and backups
private. Credential filtering has limits. Avoid importing material you
would be unwilling to show your agent or its model provider.

## Inspect before automating

After running the import command for your source, try a topic from that
history. These examples use queue retries.

```sh
gaius stats
gaius next
gaius search "queue retries" --limit 5
gaius search "queue retries" --ranking bm25 --diverse --explain
printf '%s' 'check queue retries' | gaius inject --budget 1200 --task-stdin
gaius explain --json
gaius doctor --hours 24
```

[Search](search.md) returns matching evidence. [Inject](inject.md) selects
a bundle under a budget. [Explain](retrieval.md) reads a retained injection
trace. A missing trace can indicate a skip or disabled telemetry. Run
`gaius batch` for staged summaries or `gaius quiz --report` for [review
statistics](quiz.md). Marking a summary done leaves the fact verdict
unchanged. Only record a dated check after verifying its source.

## Optional integrations

**Command hooks.** Follow [Claude Code](inject.md#claude-code),
[Codex](inject.md#codex), [Grok](inject.md#grok),
[OpenCode](inject.md#opencode), or [agy](inject.md#agy) setup. Start the
harness with the virtual environment active or give its hook runner the
installed `gaius-hook` path. Test startup before adding per-prompt retrieval. A
hook can send history to your model provider on every turn. The Claude plugin
also uses Bash and Python 3 for injection, `uvx` for MCP and, if installed,
`jq` and `mnemosyne` for post-edit memory checks.

**MCP.** For a standalone registration using the same checkout and
environment, run the following from the source directory. Skip this if
the Claude plugin already registers the server.

```sh
python -m pip install '.[mcp]'
claude mcp add gaius -- "$(command -v gaius-mcp)"
```

MCP exposes both lookups and tools that can write local facts. Review
tool permissions before connecting an agent.

**Embeddings.** From the checkout, install with
`python -m pip install '.[semantic]'`. The first model load can download
files, including during import. `gaius embed` backfills missing vectors.
CLI search and injection use an existing local embedding service at
`~/.gaius/embed.sock` and fall back to lexical scoring. Installing the
extra does not start a service. MCP can also load the model in process.

**Warm ranking.** On POSIX, run `gaius rankd serve --idle-seconds 900` in
a separate terminal. Use `gaius rankd status --json` and compare with
`gaius inject --task "queue retries" --no-rank-cache`. The
[rank worker](retrieval.md#optional-warm-ranking) caches the corpus in
RAM and serves automatic fact ranking separately from embedding.

## Follow up

- Run `gaius monitor` for a fresh report. `gaius monitor --record` saves a
  local hourly sample. See [scheduling and retention](monitor.md) and
  [alert thresholds](health-signals.md).
- Run `gaius domains` to inspect topic suggestions and uneven coverage.
  [Domain advice](domain-advice.md) explains when evidence is sufficient.
- Run `gaius actions --failed` to inspect failing or repeated tool calls across
  harnesses ([actions guide](actions.md)).
- Optional human-in-the-loop tools: [spaced fact review](quiz.md),
  [source-linked question decks](decks.md), and
  [configuration-change practice](changes.md).
- [Compare context policies](inject.md#compare-context-policies) using
  independently verified outcomes before changing the defaults.
