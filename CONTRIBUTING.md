# Contributing

The core uses Python and PyYAML. The test suite also exercises the CLI,
MCP tools, SQLite databases and subprocess hooks. Use synthetic session
fixtures and a disposable home for any manual import or hook tests.

## Dev setup

Use Python 3.11 or later. From a clean checkout, install the development
and MCP extras, plus the packages used by the integration tests.

```bash
git clone https://github.com/jkubo/gaius
cd gaius
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev,mcp]' numpy cryptography coverage
python -m pytest -q
```

For branch coverage, include the whole package and inspect the modules
your change touches. Subprocesses require separate instrumentation.
The optional semantic extra can download model weights.

```bash
python -m coverage run --branch --source=gaius -m pytest -q
python -m coverage report -m gaius/search.py gaius/rankd.py
```

## Making changes

- **Behavior changes need tests.** A PR that changes what a command does, what
  gets injected, or how facts are scored ships with a test that fails without
  the change. Bug fixes ship with a regression test.
- **Match the surrounding style.** No formatter is enforced; keep diffs
  minimal and local. Don't reflow code you aren't changing.
- **Don't add dependencies casually.** The core stays `pyyaml`-only. Anything
  heavier belongs behind an optional extra.

## Fixture rules (this one is enforced)

Test fixtures ship in the published tree and CI scans them. Do not put real
paths or endpoints in fixtures:

- No absolute home directories (`/home/<user>/...`). Use `tmp_path` or
  `~/path/to/gaius`-style placeholders.
- No real hostnames, domains, or IPs. Use `example.com` and documentation
  ranges.
- Session/config fixtures should use generic names (`build--api`,
  `my-project`), not anything copied from a live machine.

CI runs a leak scan over the whole tree — tests included — and fails the build
on hits. Writing the fixture with placeholders from the start is faster than
arguing with the scanner.

## PR expectations

1. `pytest -q` green locally on Python 3.11 or 3.12 (CI runs both).
2. Tests included for behavior changes (see above).
3. One concern per PR. Small and reviewable beats comprehensive.
4. If you change a CLI flag or command, update the matching docs page under
   `docs/` and the `CHANGELOG.md` unreleased section.

## Maintainer cadence

Development happens in a maintainer-side tree and is mirrored to this repo, so
maintainer pushes may batch several changes at once and commits can arrive in
bursts rather than one-per-change. This does not affect PRs — they are
reviewed and merged here normally. If your PR conflicts after a batch push,
rebase on `main`.

## Reporting bugs

Open an issue at https://github.com/jkubo/gaius/issues with the gaius version
(`pip show gaius-memory`), the exact command, and the output. For anything
security-sensitive, see [SECURITY.md](SECURITY.md) — do not open a public
issue.
