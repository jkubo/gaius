"""gaius actions: search the recorded tool calls, and see which ones fail or keep repeating.

Reads tool_events in telemetry.db (written by gaius-observe) through a read-only connection.
Three rules keep the answers honest:
  * A missing result is `unknown`, never a success or a failure. A call that was blocked, is still
    running or predates failure capture leaves no result row.
  * `returned` means the harness handed a result back, not that the work was right.
  * The unit counted is a step (one pipeline) inside a shell command. Agents chain steps, so whole
    commands almost never repeat while the steps in them do.
Stored arguments were redacted when written. They are redacted again here, because the patterns
have grown since the older rows. The log can show credentials no pattern knows: treat output as
private.
"""
import argparse
import json
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone

SHELL_TOOLS = frozenset({"Bash", "run_terminal_command", "shell", "exec_command", "run_command"})
MIN_SESSIONS = 3        # a step is "repeated" once this many sessions ran it
PREVIEW = 110

# One shell token: a quoted string, an operator, or plain text up to the next of either. A quote
# left open runs to the end: older rows were cut at 600 characters, often inside a script.
_QUOTED = r"""'[^']*(?:'|\Z)|"(?:[^"\\]|\\.)*(?:"|\\?\Z)|\\."""
_TOKEN = re.compile(_QUOTED + r"""|\|\||&&|;;|[|;\n]|&(?![>\d])|[^'"\\|;&\n]+|.""", re.S)
_WORD = re.compile(rf"""(?:{_QUOTED}|[^\s'"\\])+""", re.S)
_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1([^\n]*)\n(.*?)(?:\n[ \t]*\2[ \t]*(?=\n|$)|\Z)", re.S)
_ASSIGN = re.compile(r"^[A-Za-z_]\w*\+?=")
_FUNCTION = re.compile(r"^[\w-]+\(\)\{?$")
_SUBSHELL = re.compile(r"""^(?:[A-Za-z_]\w*=)?["']?(?:\$\(|\(|`)""")
_COMMAND_FIELD = re.compile(r'"(?:command|cmd|CommandLine)":"((?:[^"\\]|\\.)*)')
_VERB = re.compile(r"^[a-z][a-z0-9-]*$")
_URL_HOST = re.compile(r"https?://([A-Za-z0-9.-]+\.[A-Za-z]{2,})")

_KEYWORDS = frozenset("do done if then else elif fi while until esac in { } ( ) ! [ [[".split())
_WRAPPERS = frozenset("sudo time env command nohup exec xargs nice stdbuf timeout".split())
# Glue and output trimming: never the point of a command, so never a step of their own.
_GLUE = frozenset("""cd echo printf true false export set unset local sleep wait exit return read source .
    head tail cat grep egrep fgrep rg sed awk cut sort uniq wc tr tee less column pwd date test : mkdir
    ls break continue trap kill shift rm cp mv ln chmod touch stat diff cmp find ps pgrep pkill du df
    file basename dirname realpath readlink which type seq sha256sum md5sum xxd od mktemp printenv
    uname hostname whoami id clear fold paste join nl rev tac yes command""".split())
_SCRIPTED = re.compile(r"^(python[\d.]*|node|ruby|perl|bash|sh)$")
# Commands whose first plain word is a subcommand worth keeping, and their flags that take a value.
_VERBED = frozenset("""git kubectl gh gaius systemctl docker podman helm npm npx cargo go uv pip tessera
    ansible-vault k0 journalctl tmux brew apt terraform aws gcloud""".split())
_VALUE_FLAGS = frozenset("-n -C -c -f -l -o -p -R --namespace --context --kubeconfig --repo --git-dir --work-tree --user".split())


def _unescape(raw):
    try:
        return json.loads(f'"{raw}"')
    except ValueError:      # cut mid-escape by the length cap
        return raw.replace("\\n", "\n").replace('\\"', '"').replace("\\t", "\t").replace("\\\\", "\\")


def shell_command(args_redacted):
    """The shell command inside a stored argument summary, which may be cut short; else None."""
    m = _COMMAND_FIELD.search(args_redacted or "")
    return _unescape(m.group(1)) if m else None


def _script_label(program, body):
    """Name a throwaway script by what it touches, so that rewrites of it count as one step."""
    does = []
    if re.search(r"""open\([^)\n]*,\s*(?:mode=)?['"][wa]|write_text\(|writeFileSync""", body):
        does.append("writes a file")
    if re.search(r"json\.loads?\(|JSON\.parse", body):
        does.append("reads JSON")
    for word, name in (("sqlite3", "sqlite"), ("yaml", "yaml"), (".jsonl", "jsonl")):
        if word in body:
            does.append(name)
    hosts = sorted(set(_URL_HOST.findall(body)))
    does += hosts[:1]
    return f"{program} script" + (f" ({', '.join(does[:3])})" if does else "")


def _stage(text, bodies):
    """(label, is_glue) for one pipeline stage; label is None when it runs no program."""
    words = _WORD.findall(text)
    while words:
        w = words[0]
        inner = _SUBSHELL.sub("", w)
        if w.startswith("#") or w in ("for", "case", "select", "function"):
            return None, False      # the loop's body arrives as later stages
        if inner != w:      # X=$(cmd ...) runs cmd
            words[:1] = _WORD.findall(inner)
        elif w in _KEYWORDS or _ASSIGN.match(w) or _FUNCTION.match(w):
            words.pop(0)
        elif w in _WRAPPERS:
            words.pop(0)
            while words and (words[0].startswith("-") or re.match(r"^\d+[smh]?$", words[0])):
                words.pop(0)
        else:
            break
    if not words:
        return None, False
    program = words[0].strip("\"'`)").rsplit("/", 1)[-1]
    if not re.match(r"^[A-Za-z_][\w.+-]+$", program):
        return None, False      # not a program name, or a one-letter helper function
    if program in _GLUE:
        return program, True
    return _label(program, words, text, bodies), False


def _label(program, words, text, bodies):
    if _SCRIPTED.match(program):
        body = next((bodies[int(i)] for i in re.findall(r"\x00(\d+)\x00", text)), None)
        inline = re.search(r"\s-[ce]\s+(.*)", text, re.S)
        if body is None and inline:
            body = inline.group(1)
        if body is not None:
            return _script_label(re.sub(r"[\d.]+$", "", program), body)
        module = re.search(r"\s-m\s+([\w.]+)", text)
        if module:
            return f"{program} -m {module.group(1)}"
        target = next((w.strip("\"')") for w in words[1:] if w[0] not in "-<>$&0123456789"), None)
        return f"{program} {target.rsplit('/', 1)[-1]}" if target else program
    if program in _VERBED:
        skip = False
        for w in words[1:]:
            if skip:
                skip = False
            elif w in _VALUE_FLAGS:
                skip = True
            elif not w.startswith("-"):
                w = w.strip("\"')`")
                return f"{program} {w}" if _VERB.match(w) else program
        return program
    if program in ("curl", "wget"):
        host = _URL_HOST.search(text)
        return f"{program} {host.group(1)}" if host else program
    return program


def shell_steps(command, glue=False):
    """The distinct steps of a shell command, in order.

    A command that is only glue gives no step, or its first glue program when `glue` is set."""
    bodies, only_glue = [], []

    def stash(m):
        bodies.append(m.group(4))
        return f" \x00{len(bodies) - 1}\x00 {m.group(3)}\n"

    command = _HEREDOC.sub(stash, command)
    steps, pipeline, stage = [], [], []

    def end_stage():
        label, is_glue = _stage("".join(stage), bodies)
        stage.clear()
        if label:
            (only_glue if is_glue else pipeline).append(label)

    def end_pipeline():
        end_stage()
        step = " | ".join(dict.fromkeys(pipeline))
        pipeline.clear()
        if step and step not in steps:
            steps.append(step)

    for token in _TOKEN.findall(command):
        if token == "|":
            end_stage()
        elif token in ("||", "&&", ";", ";;", "&", "\n"):
            end_pipeline()
        else:
            stage.append(token)
    end_pipeline()
    return steps or (only_glue[:1] if glue else [])


def steps_of(tool, args_redacted, glue=False):
    if tool in SHELL_TOOLS:
        command = shell_command(args_redacted)
        return shell_steps(command, glue) if command else []
    return [tool]


def open_ro(path):
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return db


def calls_only(db):
    """SQL for the calls a harness made itself. A command inside a Codex `exec` has a row of its
    own at level 2. An empty level is a hook row, and an older database has no such column."""
    have = {r[1] for r in db.execute("PRAGMA table_info(tool_events)")}
    return "coalesce(level, 1) = 1" if "level" in have else "1"


def _add_result(known, row):
    """A call can have two result rows, a hook's and one from the session file. A failure wins over a
    plain return, and an exit code over none."""
    if row["event"] == "fail" and known.get("event") != "fail":
        known.update(event="fail", exit_code=known.get("exit_code") or None)
    known.setdefault("event", row["event"])
    for column in ("exit_code", "error_kind"):
        if known.get(column) is None:
            known[column] = row[column]


def load(db, since, *, tool=None, session=None, search=None, call=None):
    """Calls since `since`, oldest first, each joined to its result by session and call ID.
    The call ID alone is not enough: some models number their calls, so it comes back in other sessions."""
    have = {r[1] for r in db.execute("PRAGMA table_info(tool_events)")}
    extra = ", ".join(c if c in have else f"NULL AS {c}" for c in ("exit_code", "error_kind"))
    level = calls_only(db)
    results = {}
    for r in db.execute(f"SELECT session_id, call_id, event, {extra} FROM tool_events "
                        f"WHERE ts >= ? AND event != 'pre' AND call_id IS NOT NULL AND {level}", (since,)):
        _add_result(results.setdefault((r["session_id"], r["call_id"]), {}), r)
    where, params = ["ts >= ?", "event = 'pre'", level], [since]
    if tool:
        where.append("tool_name = ? COLLATE NOCASE")
        params.append(tool)
    if session:
        where.append("substr(session_id, 1, ?) = ?")
        params += [len(session), session]
    if call:
        where.append("call_id = ?")
        params.append(call)
    calls = []
    needle = search.casefold() if search else None
    for r in db.execute("SELECT ts, session_id, tool_name, args_redacted, call_id FROM tool_events "
                        f"WHERE {' AND '.join(where)} ORDER BY ts, id", params):
        args = r["args_redacted"] or ""
        if needle:
            shown = shell_command(args) if r["tool_name"] in SHELL_TOOLS else None
            if needle not in (shown or args).casefold():
                continue
        result = results.get((r["session_id"], r["call_id"])) if r["call_id"] else None
        code = result["exit_code"] if result else None
        failed = result is not None and (result["event"] == "fail" or code not in (None, 0))
        calls.append({
            "ts": r["ts"], "session": r["session_id"], "tool": r["tool_name"], "args": args,
            "call_id": r["call_id"], "exit_code": code,
            "error_kind": result["error_kind"] if result else None,
            "state": "failed" if failed else "returned" if result else "unknown",
        })
    return calls


def repeated(calls, min_sessions=MIN_SESSIONS):
    """Steps seen in at least `min_sessions` sessions, most sessions first."""
    count, sessions, last = Counter(), defaultdict(set), {}
    for c in calls:
        for step in steps_of(c["tool"], c["args"]):
            if step == c["tool"]:
                continue        # "Read, 900 times" says nothing about a missing tool
            count[step] += 1
            sessions[step].add(c["session"])
            last[step] = c["call_id"]
    rows = [{"step": s, "calls": n, "sessions": len(sessions[s]), "example": last[s]}
            for s, n in count.items() if len(sessions[s]) >= min_sessions]
    return sorted(rows, key=lambda r: (-r["calls"], -r["sessions"], r["step"]))


def failed(calls):
    """Steps that fail more than the average call does, each with a failure and what came after it.

    Ranked by failures above what the overall rate predicts, so a step does not lead only because
    it is common. A chained command does not say which of its steps failed: all of them count."""
    known = [c for c in calls if c["state"] != "unknown"]
    base = sum(c["state"] == "failed" for c in known) / len(known) if known else 0.0
    total, bad, sessions, kinds = Counter(), Counter(), defaultdict(set), defaultdict(Counter)
    example, fixed = {}, {}
    waiting = {}
    for c in known:
        for step in steps_of(c["tool"], c["args"], glue=True):
            total[step] += 1
            key = (c["session"], step)
            if c["state"] == "failed":
                bad[step] += 1
                sessions[step].add(c["session"])
                kinds[step][c["error_kind"] if c["exit_code"] is None
                            else f"exit {c['exit_code']}"] += 1
                waiting[key] = c["call_id"]
                example.setdefault(step, c["call_id"])
            elif key in waiting:
                example[step], fixed[step] = waiting.pop(key), c["call_id"]
    rows = [{"step": s, "failed": n, "calls": total[s], "sessions": len(sessions[s]),
             "kinds": dict(kinds[s].most_common(3)), "excess": round(n - base * total[s], 1),
             "example": example[s], "then_returned": fixed.get(s)}
            for s, n in bad.items()]
    return sorted(rows, key=lambda r: (-r["excess"], -r["failed"], r["step"]))


def _clean(text, limit=None):
    """Redact again, then make terminal control characters visible."""
    from gaius.telemetry import redact_text
    text = redact_text(text)
    text = re.sub(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u2028\u2029]", lambda m: f"\\x{ord(m.group()):02x}", text)
    if limit is not None:
        text = " ".join(text.split())
        text = text if len(text) <= limit else text[:limit - 1] + "…"
    return text


def _when(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%m-%d %H:%MZ")


def _shown(call):
    return shell_command(call["args"]) or call["args"]


def _state(call):
    code = call["exit_code"]
    return f"failed (exit {code})" if call["state"] == "failed" and code is not None else (
        f"failed ({call['error_kind']})" if call["state"] == "failed" else call["state"])


def _coverage(db, calls):
    states = Counter(c["state"] for c in calls)
    # Session files hold failures from before the hook recorded any: they do not move this date.
    have = {r[1] for r in db.execute("PRAGMA table_info(tool_events)")}
    hook = "source IS NOT 'store'" if "source" in have else "1"
    first = db.execute(f"SELECT min(ts) FROM tool_events WHERE event = 'fail' AND {hook}").fetchone()[0]
    return {"calls": len(calls), "returned": states["returned"], "failed": states["failed"],
            "unknown": states["unknown"], "sessions": len({c["session"] for c in calls}),
            "failures_recorded_since": first}


def _coverage_line(cov):
    line = (f"{cov['calls']} calls in {cov['sessions']} sessions: {cov['returned']} returned, "
            f"{cov['failed']} failed, {cov['unknown']} unknown")
    since = cov["failures_recorded_since"]
    return line + (f". Failures recorded since {_when(since)}; earlier ones show as unknown."
                   if since else ". No failure has been recorded yet: they show as unknown.")


def cmd_actions(args):
    """Search recorded tool calls, or list the steps that fail or repeat."""
    from gaius.telemetry import _DB_PATH
    parser = argparse.ArgumentParser(prog="gaius actions", description=cmd_actions.__doc__)
    view = parser.add_mutually_exclusive_group()
    view.add_argument("--failed", action="store_true", help="steps that fail more than average")
    view.add_argument("--repeated", action="store_true",
                      help=f"steps run in {MIN_SESSIONS} or more sessions")
    view.add_argument("--call", metavar="ID", help="one call in full, as recorded")
    parser.add_argument("--search", metavar="TEXT", help="literal text in the arguments, any case")
    parser.add_argument("--tool", help="exact tool name, such as Bash")
    parser.add_argument("--session", help="session ID or its first characters")
    parser.add_argument("--days", type=float, default=7, help="how far back (default 7)")
    parser.add_argument("--limit", type=int, default=20, help="rows to show (default 20)")
    parser.add_argument("--json", action="store_true")
    opts = parser.parse_args(args)
    if opts.limit < 1 or not 0 < opts.days < 36500:
        parser.error("--limit and --days must be positive")
    since = 0 if opts.call else time.time() - opts.days * 86400
    try:
        with closing(open_ro(_DB_PATH)) as db:
            calls = load(db, since, tool=opts.tool, session=opts.session, search=opts.search,
                         call=opts.call)
            coverage = _coverage(db, calls)
    except (sqlite3.Error, OSError) as e:
        print(f"gaius actions: cannot read {_DB_PATH}: {e}", file=sys.stderr)
        return 1

    if opts.call:
        if not calls:
            print("null" if opts.json else "No recorded call has that ID.")
            return 1
        c = calls[-1]
        if opts.json:
            print(json.dumps({**c, "args": _clean(c["args"])}, indent=2, ensure_ascii=False))
        else:
            print(f"{_when(c['ts'])}  {c['tool']}  {_state(c)}  session {c['session']}\n")
            print(_clean(_shown(c)))
        return 0

    rows = (repeated(calls) if opts.repeated else failed(calls) if opts.failed else calls[::-1])
    total, rows = len(rows), rows[:opts.limit]
    if not (opts.repeated or opts.failed):
        rows = [{**c, "args": _clean(c["args"], None if opts.json else PREVIEW)} if opts.json
                else c for c in rows]
    else:
        rows = [{**r, "step": _clean(r["step"], 160)} for r in rows]
    if opts.json:
        print(json.dumps({"schema": "gaius.actions.v1", "days": opts.days, "coverage": coverage,
                          "total_rows": total, "rows": rows}, indent=2, ensure_ascii=False))
        return 0
    print(_coverage_line(coverage))
    for r in rows:
        if opts.repeated:
            print(f"{r['calls']:6} calls {r['sessions']:4} sessions  {r['step']}")
        elif opts.failed:
            kinds = ", ".join(f"{k} ×{n}" for k, n in r["kinds"].items())
            print(f"{r['failed']:5} of {r['calls']} failed  {r['step']}  [{kinds}]")
            print(f"      failed: {r['example']}"
                  + (f"  next returned: {r['then_returned']}" if r["then_returned"] else ""))
        else:
            print(f"{_when(r['ts'])}  {_state(r):18} {r['tool']}  {_clean(_shown(r), PREVIEW)}\n"
                  f"      {r['call_id'] or 'no call ID'}")
    if total > len(rows):
        print(f"… {total - len(rows)} more; raise --limit")
    return 0
