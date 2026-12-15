#!/usr/bin/env python3
"""gaius memory — re-run the corpus's own truth claims instead of trusting their stamps.

WHY THIS EXISTS (specs/memory-render-budget.md Phase 1, proposed mnemos #276, 2026-09-11)
  The corpus is full of assertions about OTHER files: "fixed 09-10", "✅ CLOSED `abc1234`",
  "do not re-cite this as unfixed". Every one is a claim authored by a different session at a
  different time, and **nothing ever re-checks one**. Measured failure rate of hand-written
  pointers: ~30% in a single pass (mnemos #107).

  The worst class is (d) — the target contains a stale CONTRADICTION of the claim. It is
  invisible to every scanner we have, because `scan_pointer_content` fires on the *absence* of
  distinctive tokens and a stale contradiction is token-RICH (same subject, wrong value). Two
  live instances were found by hand on 2026-09-11:

    - `project_artifact_api_authz_audit.md` listed a CLOSED finding under "Still OPEN" and
      proposed the very fix the incident had refuted.
    - MEMORY.md asserted `skills/gyre.md` was "fixed 09-10". That file was last touched
      **2026-08-30**, tree clean, with both stale instructions still live. A ONE-LINE GREP
      falsifies it. Nothing ever ran that grep.

  This module runs that grep. A claim that carries a `verify:` predicate stops being prose and
  becomes a test.

DOCTRINE — trust is freshness, never a stamp
  Borrowed verbatim from `gaius attest` ("Trust = freshness of a re-checkable anchor's last
  probe, never a stamp"). A ✅ with a date is a stamp. A ✅ with a predicate that passed 20
  minutes ago is evidence. This command only ever reports the second kind.

PREDICATE SAFETY — the tessera `--done` allowlist, applied here
  A `verify:` string comes out of a memory file, and memory files are written by agents. Running
  arbitrary shell from them is a code-execution surface, so predicates follow the SAME rule the
  tessera build fence already enforces (`_unsafe_predicate` / `_PRED_FORBIDDEN`, closed 08-31
  `b1cdac2`): **ONE pipeline of allowlisted read-only data commands.** No `&&`, no `;`, no
  redirects, no command substitution, no bash/python/xargs/eval. Stages are executed with
  explicit pipes and `shell=False` — the string is never handed to a shell, even after passing
  validation. A predicate that fails validation is reported UNSAFE and is **never executed**.

AUTHORING A `verify:` — the two traps, both hit on this module's FIRST live run
  1. **A predicate that greps its own file matches ITSELF.** The `verify:` string lives in the
     frontmatter of the file it inspects, so `! grep -q 'bad text' thatfile.md` is false by
     construction — the predicate IS an occurrence of 'bad text'. Strip the frontmatter first:
     `! awk '/^---$/{n++;next} n>=2' f.md | grep -q 'bad text'`
  2. **Do not match a pattern that also appears in the prose REFUTING it.** A correction
     usually quotes the wrong claim in order to name it as wrong ("⛔ do not re-cite X"), so a
     naive want-0 grep for X hits the correction. Anchor on the PROPOSAL form, not the topic.
     Same class as the em-dash sweep rule: sweep prose, never quoted examples.

WARN-FIRST (the #119 precedent: never arm a new enforcement silently)
  `check` exits nonzero ONLY on FAILED or UNSAFE — a falsified claim or an inadmissible
  predicate. STALE and NO-VERIFIER are reported and exit 0 unless `--strict`. Nothing in this
  module writes, deletes, renders, or edits any file. It is a read-only reporter by construction.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

try:  # facade — MEMORY_DIR is resolved once in _core
    from gaius._core import MEMORY_DIR as _CORE_MEMORY_DIR
except Exception:  # pragma: no cover - standalone / test import
    _CORE_MEMORY_DIR = None


# ── configuration ────────────────────────────────────────────────────────────

# Trees walked by default. `specs/` and `user/` are included because a claim about
# system state is exactly as rottable there as in troubleshooting/.
DEFAULT_TREES = ("troubleshooting", "project", "feedback", "domain", "specs", "reference", "user")

# A claim not re-probed within this many days is STALE — the stamp has outlived its evidence.
DEFAULT_MAX_AGE_DAYS = 30

# Read-only data commands. Mirrors the tessera `--done` allowlist; additions need the same
# bar: no writes, no network, no interpreter, no argument that can become one.
ALLOWED_CMDS = frozenset({
    "git", "grep", "rg", "test", "head", "tail", "wc", "cat", "cut",
    "sort", "uniq", "tr", "awk", "sed", "jq", "yq", "diff", "basename", "dirname",
})

# `git` is allowlisted as a binary but most of its verbs are not read-only.
ALLOWED_GIT_SUBCMDS = frozenset({
    "grep", "log", "show", "diff", "ls-files", "ls-tree", "rev-parse",
    "rev-list", "cat-file", "merge-base", "describe", "status", "config",
})

# Shell operators, rejected when they appear as STANDALONE TOKENS (i.e. the author expected a
# shell). The same glyph inside a quoted argument — `awk 'n>=2'`, `sed 's/a/b/;t'` — is a
# literal byte handed to an allowlisted binary and is left alone. `|` is excluded: it is the
# one operator this grammar supports, and it is implemented with real pipes, not a shell.
_SHELL_OPERATORS = frozenset({
    "&&", "||", ";", ";;", "&", ">", ">>", ">|", "<", "<<", "<<<", "<>", "(", ")", "{", "}",
})

# Interpreters and process-spawners, rejected even if they somehow reach the command slot.
FORBIDDEN_CMDS = frozenset({
    "bash", "sh", "zsh", "dash", "ksh", "python", "python3", "perl", "ruby",
    "node", "env", "xargs", "eval", "exec", "sudo", "ssh", "curl", "wget",
    "find", "rm", "mv", "cp", "tee", "dd", "chmod", "chown", "kubectl",
})

STATUS_ORDER = ("FAILED", "UNSAFE", "STALE", "NO-VERIFIER", "OK")


# ── frontmatter ──────────────────────────────────────────────────────────────

def _read_frontmatter(path: Path) -> dict:
    """Return the YAML frontmatter of a markdown file as a dict, or {} on any problem.

    Fails OPEN (empty dict) on unreadable/undecodable/malformed files: a parse failure must
    never be reported as a falsified claim. `check` distinguishes "no claim here" from "claim
    is wrong", and a broken file belongs in the first bucket.
    """
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {}
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    # Close on a LINE that is exactly `---`, never on the substring. A naive
    # `text.split("---", 2)` truncates the block at the first `---` *inside* a value — which a
    # `verify:` predicate legitimately contains (`awk '/^---$/{...}'` strips frontmatter). That
    # silently lopped off a real gate on this module's first live run: the YAML still parsed,
    # just without the key. A structural boundary needs a structural match.
    end = next((i for i, l in enumerate(lines[1:], 1) if l.strip() == "---"), None)
    if end is None:
        return {}
    try:
        import yaml
        data = yaml.safe_load("\n".join(lines[1:end]))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def _iter_gates(root: Path, trees) -> list:
    """Collect every (path, gate-dict) pair across the given trees.

    A file participates by declaring a `gate:` mapping in frontmatter. Files without one are
    silently skipped — this command reports on claims that opted in, and says nothing about
    the 600-odd files that have not been migrated yet. Coverage is a separate question from
    correctness, and conflating them is how a scanner starts crying wolf.
    """
    out = []
    for tree in trees:
        d = root / tree
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            if p.name == "INDEX.md":
                continue
            gate = _extract_gate(_read_frontmatter(p))
            if gate:
                out.append((p, gate))
    return out


def _extract_gate(fm: dict):
    """Return the gate mapping from either supported location, or None.

    🔑 Accept BOTH `gate:` at top level and `metadata.gate:`. gaius's own frontmatter
    normalizer (the PostToolUse memory sync that stamps `originSessionId`/`modified`) rewrites
    these files and **relocates unknown top-level keys under `metadata:`** — observed live
    2026-09-11, mid-test, on a file this module had just seeded. Reading only the top level
    would make a gate silently vanish the first time any other gaius path touched its file,
    which is the exact silent-drop failure this command exists to catch. Adapt to the writer;
    do not fight it.
    """
    if not isinstance(fm, dict):
        return None
    for candidate in (fm.get("gate"), (fm.get("metadata") or {}).get("gate")
                      if isinstance(fm.get("metadata"), dict) else None):
        if isinstance(candidate, dict):
            return candidate
    return None


# ── predicate admission + execution ──────────────────────────────────────────

def _parse_pipeline(pred: str):
    """Tokenize a predicate into (negate, [stage_words, ...]). Raises ValueError on garbage.

    🔑 **This is the ONLY parser.** `validate_predicate` and `run_predicate` both call it, so
    what was admitted is byte-for-byte what executes. A validator that parses differently from
    the executor is a confused deputy: the check blesses one command and the runner runs
    another.

    Uses `shlex(punctuation_chars=True)` rather than splitting on characters, because a naive
    scan cannot tell an OPERATOR from the same glyph inside a quoted argument. Both false
    positives were hit for real on this module's first run: `awk '… n>=2'` was rejected for a
    "redirect", and `{n++;next}` for a "command separator". The documented tessera trap is the
    mirror image — a `|` inside a regex alternation `(a|b)` naively splits as a pipe. Quoting
    is structure; respect it.
    """
    if not isinstance(pred, str) or not pred.strip():
        raise ValueError("empty predicate")
    if len(pred) > 500:
        raise ValueError("predicate over 500 chars")

    lex = shlex.shlex(pred.strip(), posix=True, punctuation_chars=True)
    lex.whitespace_split = True
    try:
        tokens = list(lex)
    except ValueError as e:
        raise ValueError(f"unparseable predicate ({e})")
    if not tokens:
        raise ValueError("empty predicate")

    negate = False
    if tokens[0] == "!":
        negate, tokens = True, tokens[1:]
        if not tokens:
            raise ValueError("negation with no predicate")

    stages, cur = [], []
    for t in tokens:
        if t == "|":
            stages.append(cur); cur = []
        elif t in _SHELL_OPERATORS:
            raise ValueError(f"shell operator {t!r} — one pipeline of data commands only")
        elif "$(" in t or "`" in t:
            raise ValueError("command substitution is not permitted")
        else:
            cur.append(t)
    stages.append(cur)

    if any(not s for s in stages):
        raise ValueError("empty pipeline stage")
    if len(stages) > 6:
        raise ValueError("pipeline deeper than 6 stages")
    return negate, stages


def validate_predicate(pred: str):
    """Return (ok, reason). A predicate is ONE pipeline of allowlisted read-only commands.

    Rejects rather than sanitises: there is no attempt to strip a dangerous token and run the
    remainder, because a predicate the author did not write is not the predicate they meant.

    🔑 The load-bearing control is the **command allowlist**, not metacharacter hunting.
    Execution is `shell=False` with explicit pipes, so no shell ever interprets an argument —
    a `>` inside `awk 'n>=2'` is a literal byte handed to awk. What actually matters is which
    BINARY runs and whether its arguments can make it load an external program.
    """
    try:
        _negate, stages = _parse_pipeline(pred)
    except ValueError as e:
        return False, str(e)

    for words in stages:
        cmd = os.path.basename(words[0])
        args = words[1:]
        if cmd in FORBIDDEN_CMDS:
            return False, f"{cmd!r} is not a read-only data command"
        if cmd not in ALLOWED_CMDS:
            return False, f"{cmd!r} is not in the allowlist"

        # An allowlisted binary can still be talked into running someone else's program.
        # `awk -f prog.awk` / `sed -f script.sed` / `jq -f filter` load code from a file, and
        # `git -c core.pager=sh` executes through a config override. These are the documented
        # escapes from the tessera `--done` fence; refuse them here for the same reason.
        if cmd in ("awk", "sed", "jq", "yq") and any(
                a == "-f" or a.startswith("--file") or a.startswith("--from-file") for a in args):
            return False, f"{cmd} -f loads an external program file"
        if cmd == "git":
            # Position matters. `git -c core.pager=sh log` executes; `git grep -c foo` is
            # grep's COUNT flag and is harmless. Only global options — the ones BEFORE the
            # subcommand — can reconfigure git itself.
            sub_idx = next((i for i, a in enumerate(args) if not a.startswith("-")), None)
            if sub_idx is None:
                return False, "git with no subcommand"
            globals_, sub = args[:sub_idx], args[sub_idx]
            # `-c` is position-scoped because it collides with grep's count flag.
            # `--exec-path` collides with nothing, so refuse it anywhere.
            if "-c" in globals_:
                return False, "git -c can inject execution (core.pager=<cmd>)"
            if any(a.startswith("--exec-path") for a in args):
                return False, "git --exec-path relocates the binary directory"
            if sub not in ALLOWED_GIT_SUBCMDS:
                return False, f"git {sub!r} is not a read-only subcommand"
        if any(a in ("-exec", "-execdir", "--exec", "-ok") for a in args):
            return False, "-exec spawns a child process"
    return True, ""


def run_predicate(pred: str, cwd: Path, timeout: int = 20):
    """Execute a validated predicate. Return (passed, detail).

    Stages are wired together with explicit pipes and `shell=False`; the predicate string never
    reaches a shell. Truth is the LAST stage's exit status, inverted if the predicate opened
    with `!` — matching shell semantics without a shell.

    ⚠ `grep -q` under a pipeline returns 141 (SIGPIPE) when the pattern MATCHES and a later
    stage closes early — the documented inversion that made 297/300 gates pass on content they
    reject. Nothing here sets pipefail, and the last stage is the one read, so a single-stage
    `grep -q` is safe. Prefer single-stage predicates anyway.
    """
    try:
        negate, stages = _parse_pipeline(pred)   # same parser validate_predicate used
    except ValueError as e:
        return False, str(e)

    procs, prev_stdout = [], None
    try:
        for i, words in enumerate(stages):
            last = (i == len(stages) - 1)
            p = subprocess.Popen(
                words, cwd=str(cwd), shell=False,
                stdin=prev_stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if last else subprocess.DEVNULL,
            )
            if prev_stdout is not None:
                prev_stdout.close()          # let the upstream stage see EPIPE
            prev_stdout = p.stdout
            procs.append(p)
        out, err = procs[-1].communicate(timeout=timeout)
        for p in procs[:-1]:
            p.wait(timeout=2)
        rc = procs[-1].returncode
    except FileNotFoundError as e:
        return False, f"command not found: {e.filename}"
    except subprocess.TimeoutExpired:
        for p in procs:
            p.kill()
        return False, f"timed out after {timeout}s"
    except OSError as e:
        return False, f"exec error: {e}"

    passed = (rc == 0)
    if negate:
        passed = not passed
    # Show the negation explicitly: a negated predicate that "exit 0"s reads as a pass to anyone
    # skimming, when exit 0 is precisely why it FAILED.
    detail = f"exit {rc} (negated ⇒ {'pass' if passed else 'fail'})" if negate else f"exit {rc}"
    tail = (err or b"").decode("utf-8", "replace").strip().splitlines()
    if tail:
        detail += f" — {tail[0][:120]}"
    return passed, detail


# ── evaluation ───────────────────────────────────────────────────────────────

def _age_days(value) -> float:
    """Days since an ISO-ish date in frontmatter. Returns inf when absent/unparseable, so a
    claim with no recorded probe sorts as maximally stale rather than silently fresh."""
    if not value:
        return float("inf")
    s = str(value).strip()[:10]
    try:
        d = _dt.date.fromisoformat(s)
    except ValueError:
        return float("inf")
    return (_dt.date.today() - d).days


def evaluate(path: Path, gate: dict, root: Path, max_age: int) -> dict:
    """Evaluate one gate block into a result record. Never writes, never raises."""
    rec = {
        "file": str(path.relative_to(root)) if str(path).startswith(str(root)) else str(path),
        "severity": str(gate.get("severity", "normal")),
        "claim": str(gate.get("claim", "")).strip(),
        "verify": str(gate.get("verify", "")).strip(),
        "verified": str(gate.get("verified", "")).strip(),
        "age_days": None,
        "status": "NO-VERIFIER",
        "detail": "",
    }

    expires = gate.get("expires")
    if expires and _age_days(expires) >= 0 and str(expires).strip():
        try:
            if _dt.date.fromisoformat(str(expires).strip()[:10]) < _dt.date.today():
                rec["status"] = "STALE"
                rec["detail"] = f"gate expired {expires}"
                return rec
        except ValueError:
            pass

    if not rec["verify"]:
        rec["detail"] = "no verify: predicate — claim is unfalsifiable"
        return rec

    ok, reason = validate_predicate(rec["verify"])
    if not ok:
        rec["status"] = "UNSAFE"
        rec["detail"] = reason
        return rec                      # never executed

    cwd = gate.get("verify_cwd") or root
    cwd = Path(os.path.expanduser(str(cwd)))
    if not cwd.is_dir():
        rec["status"] = "UNSAFE"
        rec["detail"] = f"verify_cwd does not exist: {cwd}"
        return rec

    passed, detail = run_predicate(rec["verify"], cwd)
    rec["detail"] = detail
    if not passed:
        rec["status"] = "FAILED"
        return rec

    age = _age_days(rec["verified"])
    rec["age_days"] = None if age == float("inf") else int(age)
    # The predicate just passed, so the claim is true NOW regardless of the recorded stamp.
    # STALE here means the *record* is old, not that the claim is wrong — surfaced so a
    # future `render` can decay its rank, never to imply the content is suspect.
    rec["status"] = "STALE" if age > max_age else "OK"
    if rec["status"] == "STALE":
        rec["detail"] = ("never recorded a probe" if age == float("inf")
                         else f"last probe {int(age)}d ago (>{max_age}d)") + f"; predicate passes ({detail})"
    return rec


# ── reporting ────────────────────────────────────────────────────────────────

_COLOR = {"FAILED": "\033[31;1m", "UNSAFE": "\033[35;1m", "STALE": "\033[33m",
          "NO-VERIFIER": "\033[90m", "OK": "\033[32m"}
_RESET = "\033[0m"


def _render(records, show_ok: bool, use_color: bool) -> str:
    def c(status):
        return f"{_COLOR.get(status,'')}{status:<12}{_RESET}" if use_color else f"{status:<12}"

    lines, counts = [], {s: 0 for s in STATUS_ORDER}
    for r in records:
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    order = {s: i for i, s in enumerate(STATUS_ORDER)}
    for r in sorted(records, key=lambda r: (order.get(r["status"], 9), r["file"])):
        if r["status"] == "OK" and not show_ok:
            continue
        lines.append(f"{c(r['status'])} {r['file']}")
        if r["claim"]:
            lines.append(f"             claim: {r['claim'][:150]}")
        if r["status"] != "OK":
            lines.append(f"             {r['detail'][:150]}")
            if r["verify"]:
                lines.append(f"             verify: {r['verify'][:150]}")
    summary = "  ".join(f"{s}={counts.get(s,0)}" for s in STATUS_ORDER)
    lines.append("")
    lines.append(summary)
    if counts.get("FAILED"):
        lines.append("🔴 A FAILED claim means the corpus asserts something its own predicate "
                     "refutes. Correct the TARGET first, then the claim — never the reverse.")
    if counts.get("UNSAFE"):
        lines.append("🟣 UNSAFE predicates were NOT executed. One pipeline of allowlisted "
                     "read-only data commands; no &&, no redirects, no interpreters.")
    return "\n".join(lines)


# ── command ──────────────────────────────────────────────────────────────────

def cmd_memory(argv) -> int:
    parser = argparse.ArgumentParser(
        prog="gaius memory",
        description="Re-run the corpus's own truth claims (specs/memory-render-budget.md Phase 1). "
                    "Read-only: never writes, renders, or deletes.",
    )
    sub = parser.add_subparsers(dest="sub", required=True)

    chk = sub.add_parser("check", help="re-run every gate: verify predicate and report")
    chk.add_argument("--root", default=None,
                     help="memory dir (default: gaius MEMORY_DIR)")
    chk.add_argument("--tree", action="append", default=None,
                     help="limit to a tree (repeatable); default: " + " ".join(DEFAULT_TREES))
    chk.add_argument("--severity", default=None,
                     choices=["critical", "high", "normal"],
                     help="only gates at this severity")
    chk.add_argument("--max-age", type=int, default=DEFAULT_MAX_AGE_DAYS,
                     help=f"days before a passing claim is STALE (default {DEFAULT_MAX_AGE_DAYS})")
    chk.add_argument("--show-ok", action="store_true", help="list passing gates too")
    chk.add_argument("--strict", action="store_true",
                     help="also exit nonzero on STALE / NO-VERIFIER")
    chk.add_argument("--json", action="store_true")

    args = parser.parse_args(argv)

    root = Path(os.path.expanduser(args.root)) if args.root else (
        Path(_CORE_MEMORY_DIR) if _CORE_MEMORY_DIR else None)
    if root is None or not root.is_dir():
        print("gaius memory: cannot resolve the memory dir — pass --root", file=sys.stderr)
        return 2

    trees = tuple(args.tree) if args.tree else DEFAULT_TREES
    gates = _iter_gates(root, trees)
    if args.severity:
        gates = [(p, g) for p, g in gates if str(g.get("severity", "normal")) == args.severity]

    records = [evaluate(p, g, root, args.max_age) for p, g in gates]

    if args.json:
        print(json.dumps({"root": str(root), "trees": list(trees),
                          "count": len(records), "records": records}, indent=2))
    else:
        if not records:
            print(f"gaius memory check: no `gate:` blocks found under {root} "
                  f"({', '.join(trees)}).\n"
                  "This is coverage, not health — see specs/memory-render-budget.md for the "
                  "frontmatter shape, and seed the highest-severity gates first.")
            return 0
        print(_render(records, args.show_ok, use_color=sys.stdout.isatty()))

    bad = sum(1 for r in records if r["status"] in ("FAILED", "UNSAFE"))
    if args.strict:
        bad += sum(1 for r in records if r["status"] in ("STALE", "NO-VERIFIER"))
    return 1 if bad else 0


COMMANDS = {"memory": cmd_memory}
