"""Bounded advisory context for AI coding agent command hooks (Claude Code, Codex, Grok, OpenCode, agy)."""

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
HARNESSES = _observer["HARNESSES"]
MAX_ENVELOPE_BYTES = 1024 * 1024
MAX_CONTEXT_BYTES = 9500
_MISSES = {"No entries meet scoring threshold for injection.", "No corpus entries available."}
_DISABLE_FLAGS = {
    "grok": "grok-inject-disabled",
    "opencode": "opencode-inject-disabled",
    "agy": "agy-inject-disabled",
}


def _number(name, default, low, high):
    value = os.environ.get(name, "")
    if value.isascii() and value.isdigit() and len(value) <= 5 and low <= int(value) <= high:
        return int(value)
    return default


def _fit(text, *, whole_notes=False):
    """Stay under Claude's character limit and approximate Codex's token limit."""
    raw = text.encode()
    if len(raw) <= MAX_CONTEXT_BYTES:
        return text, _units(text), False
    marker = "\n\n[Gaius shortened this context. Verify incomplete notes against their sources.]"
    prefix = raw[:MAX_CONTEXT_BYTES - len(marker.encode())].decode(errors="ignore")
    # Prefer a complete line to a partial command, fact or provenance stamp.
    if "\n" in prefix:
        prefix = prefix.rsplit("\n", 1)[0]
    if whole_notes:
        # The CLI emits mined notes last, after curated context. Never show
        # just the first few controls when the byte envelope is exhausted.
        prefix = prefix.partition("\n## Retrieved Corpus Notes\n")[0].rstrip()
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


def _agy_typed(payload):
    """True when a human began this agy turn (not a timer, background task or peer message)."""
    path = payload.get("transcriptPath")
    if not isinstance(path, str) or not path:
        return True
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - (1 << 20)))
            for line in reversed(fh.read().splitlines()):
                if b'"USER_INPUT"' in line or b'"PLANNER_RESPONSE"' in line:
                    kind = json.loads(line).get("type")
                    if kind in ("USER_INPUT", "PLANNER_RESPONSE"):
                        return kind == "USER_INPUT"
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return True


def _check_scope(command, harness, payload, sid, env):
    """Fail-closed scope check for harnesses that require retire.exclude_dirs configuration."""
    if harness == "agy":
        folders = [
            f for f in (payload.get("cwd"), *(payload.get("workspacePaths") or []))
            if isinstance(f, str) and f
        ]
        if not folders:
            return False
        scope_cmd = [*command, "agy-scope", "--session", "--", *folders]
    elif harness == "opencode":
        if not isinstance(sid, str) or not sid:
            return False
        scope_cmd = [*command, "opencode-scope", sid]
    else:
        return True
    try:
        res = subprocess.run(
            scope_cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
        )
        return res.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _emit(event, harness, context):
    if harness == "agy":
        print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": context}}]}), flush=True)
        return
    print(json.dumps({"hookSpecificOutput": {"hookEventName": event,
                                             "additionalContext": context}}), flush=True)


def _run(args, prompt, attempt, harness, declared=None, payload=None, sid=""):
    """Publish only a completed result. Never echo a CLI error or put a task in argv."""
    payload = payload or {}
    if declared is None:
        declared = "codex" if getattr(args, "codex", False) else (getattr(args, "harness", None) or "")
    command = _cli(args)
    if not command:
        if harness != "agy":
            print(json.dumps({"systemMessage": "Gaius injection needs a local gaius CLI with "
                              "--task-stdin support."}), flush=True)
        _observer["finish"](attempt, "unavailable", 127)
        return
    env = dict(os.environ, GAIUS_HOOK_ACTIVE="1", GAIUS_DELIVERY_ID=attempt,
               GAIUS_HOOK_HARNESS=harness, GAIUS_HOOK_DECLARED=declared)
    if harness in ("agy", "opencode") and not _check_scope(command, harness, payload, sid, env):
        _observer["finish"](attempt, "no_match", 0)
        return
    startup = args.event == "SessionStart"
    budget = _number("GAIUS_INJECT_BUDGET" if startup else "GAIUS_PROMPT_BUDGET",
                     2000 if startup else 1200, 1, 2500)
    skills = _number("GAIUS_SKILLS_BUDGET" if startup else "GAIUS_PROMPT_SKILLS_BUDGET",
                     1500 if startup else 0, 0, 2500)
    timeout = 12 if startup else 8
    inject_cmd = [*command, "inject", "--format", "plain", "--budget", str(budget),
                  "--skills-budget", str(skills)]
    if not startup:
        inject_cmd.extend(["--task-stdin", "--no-always-skills"])
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    run_cwd = cwd if cwd and os.path.isdir(cwd) else None
    try:
        result = subprocess.run(inject_cmd, input=prompt.encode(), env=env, cwd=run_cwd,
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
        if rc == 2 and harness != "agy":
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
    policy = env.get(f"GAIUS_{harness.upper()}_CONTEXT_POLICY", env.get("GAIUS_CONTEXT_POLICY"))
    context, inline, clipped = _fit(
        text, whole_notes=not startup and policy in ("adaptive", *HARNESSES))
    if context:
        _emit(args.event, harness, context)
    _observer["finish"](attempt, "no_match" if miss else "ok", rc,
                        0 if miss else _units(text), 0 if miss else inline, context, clipped)


def _resolve_harness(args, payload):
    declared = "codex" if args.codex else (args.harness or "")
    if declared:
        return declared, declared
    harness = _observer["harness_of"](payload)
    if not harness:
        env_harness = os.environ.get("GAIUS_HOOK_HARNESS", "")
        if env_harness in HARNESSES:
            harness = env_harness
        elif os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID"):
            harness = "codex"
        elif os.environ.get("OPENCODE_SESSION_ID"):
            harness = "opencode"
        elif os.environ.get("ANTIGRAVITY_CONVERSATION_ID") or os.environ.get("ANTIGRAVITY_AGENT"):
            harness = "agy"
        elif os.environ.get("GROK_SESSION_ID") or os.environ.get("GROK_AGENT"):
            harness = "grok"
        else:
            harness = "claude"
    return harness, ""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("event", choices=("SessionStart", "UserPromptSubmit", "PreInvocation"))
    parser.add_argument("--harness", choices=HARNESSES, default=None,
                        help="Attribute this invocation to a supported harness")
    parser.add_argument("--codex", action="store_true", help="Alias for --harness codex")
    parser.add_argument("--plugin", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--uvx", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    startup = args.event == "SessionStart"
    if args.plugin and not startup and os.environ.get("GAIUS_PROMPT_INJECT") != "1":
        return 0
    standalone = "gaius-inject-session-start" if startup else "gaius-inject-prompt"
    if (not args.harness or args.harness in ("claude", "codex")) and os.environ.get("GAIUS_PLUGIN_HOOKS") != "force":
        if os.access(Path.home() / ".local/bin" / standalone, os.X_OK):
            return 0
    attempt = ""
    try:
        raw = sys.stdin.buffer.read(MAX_ENVELOPE_BYTES + 1)
        if len(raw) > MAX_ENVELOPE_BYTES:
            return 0
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return 0
        harness, declared = _resolve_harness(args, payload)
        if harness not in HARNESSES:
            return 0
        flag = _DISABLE_FLAGS.get(harness)
        if flag and (Path.home() / ".gaius" / flag).exists():
            return 0
        if harness != "agy" and payload.get("hook_event_name", args.event) != args.event:
            return 0
        if startup and payload.get("source") == "resume":
            return 0
        if harness == "agy":
            sid = payload.get("conversationId") or payload.get("session_id")
            root_sid = payload.get("rootConversationId") or sid
            if not isinstance(sid, str) or not sid or root_sid != sid:
                return 0
            if not startup and (payload.get("invocationNum") or not _agy_typed(payload)):
                return 0
            prompt = "" if startup else (payload.get("lastUserInput") or payload.get("prompt"))
        elif harness == "opencode":
            sid = payload.get("session_id") or payload.get("session")
            prompt = "" if startup else (payload.get("prompt") if "prompt" in payload else payload.get("text"))
        else:
            sid = payload.get("session_id") or payload.get("sessionId")
            prompt = "" if startup else payload.get("prompt")
        if not startup and (not isinstance(prompt, str) or not prompt.strip()
                            or len(prompt) > 65536 or "\0" in prompt):
            return 0
        event_name = "UserPromptSubmit" if args.event == "PreInvocation" else args.event
        attempt = _observer["begin"](event_name, harness,
                                     sid if isinstance(sid, str) else "")
        _run(args, prompt, attempt, harness, declared, payload, sid)
    except (OSError, ValueError, RecursionError):
        _observer["finish"](attempt, "error", None)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
