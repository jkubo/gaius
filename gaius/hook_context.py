"""Bounded advisory context for Claude Code and Codex command hooks."""

import argparse
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys


# The plugin also runs this file directly in an isolated Python interpreter
# without the package installed. Only the standard library is required.
_observer = runpy.run_path(str(Path(__file__).with_name("hook_observer.py")))
_units = _observer["units"]
MAX_ENVELOPE_BYTES = 1024 * 1024
MAX_CONTEXT_BYTES = 9500
_MISSES = {"No entries meet scoring threshold for injection.", "No corpus entries available."}


def _number(name, default, low, high):
    value = os.environ.get(name, "")
    if value.isascii() and value.isdigit() and len(value) <= 5 and low <= int(value) <= high:
        return int(value)
    return default


def _fit(text):
    """Stay under Claude's character limit and approximate Codex's token limit."""
    raw = text.encode()
    if len(raw) <= MAX_CONTEXT_BYTES:
        return text, _units(text), False
    marker = "\n\n[Gaius shortened this context. Verify incomplete notes against their sources.]"
    prefix = raw[:MAX_CONTEXT_BYTES - len(marker.encode())].decode(errors="ignore")
    # Prefer a complete line to a partial command, fact or provenance stamp.
    if "\n" in prefix:
        prefix = prefix.rsplit("\n", 1)[0]
    return prefix + marker, _units(prefix), True


def _cli(args):
    if not args.plugin:
        # A console entry point was installed into the same environment as
        # gaius. Do not run a different gaius executable found on PATH.
        # -P avoids importing from the project cwd while keeping user installs.
        return [sys.executable, "-P", "-m", "gaius"]
    local = Path.home() / ".local/bin/gaius"
    installed = shutil.which("gaius")
    if installed or os.access(local, os.X_OK):
        return [installed or str(local)]
    if args.event == "SessionStart" and args.uvx and shutil.which("uvx"):
        return ["uvx", "--from", args.uvx, "gaius"]
    return []


def _run(args, prompt, attempt):
    """Publish only a completed result. Never echo a CLI error or put a task in argv."""
    command = _cli(args)
    if not command:
        print(json.dumps({"systemMessage": "Gaius injection needs a local gaius CLI with "
                          "--task-stdin support."}), flush=True)
        _observer["finish"](attempt, "unavailable", 127)
        return
    startup = args.event == "SessionStart"
    budget = _number("GAIUS_INJECT_BUDGET" if startup else "GAIUS_PROMPT_BUDGET",
                     2000 if startup else 1200, 1, 2500)
    skills = _number("GAIUS_SKILLS_BUDGET" if startup else "GAIUS_PROMPT_SKILLS_BUDGET",
                     1500 if startup else 0, 0, 2500)
    timeout = 12 if startup else 8
    command.extend(["inject", "--format", "plain", "--budget", str(budget),
                    "--skills-budget", str(skills)])
    if not startup:
        command.extend(["--task-stdin", "--no-always-skills"])
    env = dict(os.environ, GAIUS_HOOK_ACTIVE="1", GAIUS_DELIVERY_ID=attempt)
    try:
        result = subprocess.run(command, input=prompt.encode(), env=env,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                timeout=_number("GAIUS_INJECT_TIMEOUT", timeout, 1, timeout))
    except subprocess.TimeoutExpired:
        _observer["finish"](attempt, "timeout", 124)
        return
    except OSError:
        _observer["finish"](attempt, "unavailable", 127)
        return
    rc = result.returncode
    if rc:
        if rc == 2:
            print(json.dumps({"systemMessage": "Gaius rejected the hook arguments. Check the "
                              "budgets and upgrade the CLI for --task-stdin support."}), flush=True)
        _observer["finish"](attempt, "timeout" if rc == 124 else "error", rc)
        return
    text = result.stdout.decode().strip()
    if not text:
        _observer["finish"](attempt, "empty", rc)
        return
    miss = text.partition("\n")[0] in _MISSES
    if miss:
        # An independent policy can follow the no-match notice.
        tail = text.partition("\n")[2].strip()
        text = tail if tail.startswith("## Control plane policy\n") else ""
    context, inline, clipped = _fit(text)
    if context:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": args.event,
                                                 "additionalContext": context}}), flush=True)
    _observer["finish"](attempt, "no_match" if miss else "ok", rc,
                        0 if miss else _units(text), 0 if miss else inline, context, clipped)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("event", choices=("SessionStart", "UserPromptSubmit"))
    parser.add_argument("--codex", action="store_true", help="Attribute this invocation to Codex")
    parser.add_argument("--plugin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--uvx", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    startup = args.event == "SessionStart"
    if args.plugin and not startup and os.environ.get("GAIUS_PROMPT_INJECT") != "1":
        return 0
    standalone = "gaius-inject-session-start" if startup else "gaius-inject-prompt"
    if os.environ.get("GAIUS_PLUGIN_HOOKS") != "force" and os.access(
            Path.home() / ".local/bin" / standalone, os.X_OK):
        return 0
    attempt = ""
    try:
        raw = sys.stdin.buffer.read(MAX_ENVELOPE_BYTES + 1)
        if len(raw) > MAX_ENVELOPE_BYTES:
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict) or payload.get("hook_event_name", args.event) != args.event:
            return 0
        if startup and payload.get("source") == "resume":
            return 0
        prompt = "" if startup else payload.get("prompt")
        if not startup and (not isinstance(prompt, str) or not prompt.strip()
                            or len(prompt) > 65536 or "\0" in prompt):
            return 0
        sid = payload.get("session_id")
        codex = args.codex or payload.get("turn_id") or os.environ.get("CODEX_THREAD_ID")
        attempt = _observer["begin"](args.event, "codex" if codex else "claude",
                                     sid if isinstance(sid, str) else "")
        _run(args, prompt, attempt)
    except (OSError, ValueError, RecursionError):
        _observer["finish"](attempt, "error", None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
