"""gaius.concord_tree — who runs what right now, drawn like `tree`.

    operator (the session that runs graphs)
    └── graph
        └── the sessions and checks in it, each under the one it waits for

Three sources, none of them written here: the leases (concord_lead), the graph files the leads
keep, and what is really open (tmux and the roster). A graph file says what its lead last wrote
down, so the live state of a pane is shown next to it and never replaced by it. `--json` is the
same tree for a page, already in words, so that a page and a terminal cannot disagree.
"""
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
import time
from collections import Counter

from gaius import concord as cc
from gaius import concord_lead as cl

GRAPHS = "~/.gaius/graphs"
SHELLS = {"bash", "zsh", "sh", "fish"}
SPINNER = re.compile("[\u2801-\u28ff]")  # agents put a braille spinner in the title during a turn
STATES = {"busy": "working", "working": "working", "idle": "idle", "waiting": "waiting", "shell": "background job"}


# ── what is open ────────────────────────────────────────────────────────────────────

def _tmux():
    """[(session, pid, program, title)] for every pane, or None when tmux cannot be asked."""
    fields = "#{session_name}\t#{pane_pid}\t#{pane_current_command}\t#{pane_title}"
    try:
        p = subprocess.run(["tmux", "list-panes", "-a", "-F", fields],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode:
        return [] if "no server running" in p.stderr or "No such file" in p.stderr else None
    return [tuple(x.split("\t", 3)) for x in p.stdout.splitlines() if x.count("\t") >= 3]


class _Live:
    """The roster and tmux, joined: which session sits in which pane."""

    def __init__(self):
        self.rows = {j["sessionId"]: j for j in cc._read_registry()}
        self.alive = {sid for sid, j in self.rows.items() if cc._registry_live(j)}
        self.panes, self.inside = _tmux(), {}
        for sid, j in self.rows.items():
            above = cc._ppid_chain(j["pid"]) if j.get("pid") and sid in self.alive else ()
            for name, pid, program, title in self.panes or ():
                if j.get("pid"):
                    here = pid.isdigit() and int(pid) in above
                else:  # Codex publishes no pid; its title starts with the thread's name
                    here = (cc._harness_kind(program) == j.get("harness") and j.get("name")
                            and SPINNER.sub("", title).split(" | ")[0].strip() == j["name"])
                if here:
                    self.inside.setdefault(name, []).append(sid)

    def session(self, sid, harness=""):
        j = self.rows.get(sid, {})
        pane = next((n for n, sids in self.inside.items() if sid in sids), "")
        live = sid in self.alive or bool(pane)
        state = STATES.get(j.get("status"), "open") if live else "not running"
        if live and state == "open" and pane:
            state = self.pane(pane, look_inside=False)
        return {"id": sid, "name": j.get("name") or sid[:12], "harness": j.get("harness") or harness,
                "live": live, "state": state, "pane": pane}

    def unlisted(self):
        """[(pane, harness)] with an agent in front that the roster does not know (any more)."""
        return sorted({(p[0], h) for p in self.panes or () if p[0] not in self.inside
                       for h in [cc._harness_kind(p[2])] if h})

    def pane(self, name, look_inside=True):
        if self.panes is None:
            return "unknown"
        here = [p for p in self.panes if p[0] == name]
        if not here:
            return "closed"
        # What a harness says of its own session comes first; Codex and Grok say nothing.
        known = [STATES[k] for k in (self.rows[s].get("status") for s in self.inside.get(name, ())
                                     if look_inside) if k in STATES]
        if known:
            return "waiting" if "waiting" in known else "working" if "working" in known else known[0]
        if any(SPINNER.search(p[3]) for p in here):
            return "working"
        return "agent exited" if all(p[2] in SHELLS for p in here) else "open"


# ── graphs ──────────────────────────────────────────────────────────────────────────

def _shape(nodes, edges):
    """Nest each node under the one it waits for. A node that waits for several goes back to the
    graph's own level and names them, so nothing is drawn twice."""
    ids = {n["id"]: n for n in nodes}
    before = {i: [] for i in ids}
    for a, b in edges:
        if a in ids and b in ids and a != b and a not in before[b]:
            before[b].append(a)
    top, placed = [], set()

    def put(node, into):
        if node["id"] in placed:
            return
        placed.add(node["id"])
        into.append(node)
        for m in ids.values():
            if before[m["id"]] == [node["id"]]:
                put(m, node["children"])

    for n in ids.values():
        if len(before[n["id"]]) != 1:
            put(n, top)
    for n in ids.values():  # a loop has no first node
        put(n, top)
    for n in top:
        n["after"] = before[n["id"]]
    return top


def _doing(node, st):
    """(what the graph file says of this node, in words; whether it waits for the operator)"""
    kind = st.get("class") or ""
    if node.get("waiting_on") == "operator" or kind == "waiting_on_operator":
        question = str(st.get("question") or "").strip()
        return "waits for you" + (f": {question}" if question else ""), True
    if kind == "accepted":
        return "done", False
    phases = [p for p in node.get("phases") or [] if isinstance(p, dict)]
    names = [p.get("name") for p in phases]
    step = node.get("current_phase") or ""
    if step in names:
        n = names.index(step)
        when = phases[n].get("not_before")
        step = f"{step} {n + 1}/{len(names)}" if len(names) > 1 else step
        if kind == "waiting_on_clock" and when:
            step += f", not before {when}"
    word = {"in_turn": "", "waiting_on_edge": "waiting", "waiting_on_clock": "waiting",
            "due": "due"}.get(kind, "")
    return ": ".join(x for x in (word, str(step)) if x), False


def _node(nid, role="worker", pane="", live="", doing="", needs_you=False):
    return {"id": str(nid), "role": role, "pane": pane, "live": live, "doing": doing,
            "needs_you": needs_you, "after": [], "children": []}


def _read_file(path, live):
    """One graph file as (name, nodes, edges). Its lead may be writing it, so any shape can come."""
    import yaml
    with open(path, encoding="utf-8") as f:
        d = yaml.safe_load(f)
    status = d.get("status") or {}
    nodes = []
    for n in d["nodes"]:
        doing, needs_you = _doing(n, status.get(n["id"]) or {})
        pane = str(n.get("tmux") or "").partition(":")[0]  # it may name a window too
        nodes.append(_node(n["id"], str(n.get("role") or ""), pane,
                           live.pane(pane) if pane else "", doing, needs_you))
    return (str(d.get("name") or _stem(path)), nodes,
            [(e["from"], e["to"]) for e in d.get("edges") or []])


def _stem(path):
    return os.path.basename(path).rsplit(".", 1)[0]


def _graph(name, nodes=(), edges=(), updated=0, error=""):
    return {"name": name, "left": "", "lead": None, "updated": updated, "error": error,
            "open": False, "needs_you": any(n["needs_you"] for n in nodes),
            "nodes": list(nodes), "edges": list(edges)}


def _files(live):
    out = {}
    folder = os.path.expanduser(os.environ.get("GAIUS_GRAPHS") or GRAPHS)
    for path in sorted(glob.glob(os.path.join(glob.escape(folder), "*.yaml"))):
        try:
            name, nodes, edges = _read_file(path, live)
            g = _graph(name, nodes, edges, int(os.path.getmtime(path)))
        except Exception:  # one bad file must not hide the others
            g = _graph(_stem(path), error="its file cannot be read")
        if g["name"] in out:  # a copied file still has the name of the first one
            g["name"] += f" ({os.path.basename(path)})"
        out[g["name"]] = g
    return out


def _seat(graph, lease, live):
    """Put the lease's workers on the graph's nodes; one the file does not know is added."""
    free = {n["id"]: n for n in graph["nodes"]}
    taken = set(free)
    for sid, seat in lease["workers"].items():
        s = live.session(sid, seat["harness"])
        node = free.pop(seat["node"], None)
        if node is None:
            nid = seat["node"] or s["name"]
            nid = f"{nid} {sid[-6:]}" if nid in taken else nid  # two sessions can share a name
            taken.add(nid)
            graph["nodes"].append(_node(nid, pane=s["pane"], live=s["state"]))
        elif not node["pane"]:
            node.update(live=s["state"], pane=s["pane"])


# ── the tree ────────────────────────────────────────────────────────────────────────

def build(conn):
    """The whole report. An agent gets only the graph it has a seat in, as in `lead list`."""
    at, live, everything = cc._utcnow(), _Live(), cl.caller()[2]
    error, leases = "", []
    try:
        leases = [x for x in cl.visible(cl.load(conn)[0]) if cl._active(x, at)]
    except cl.StateError as e:
        error = str(e)
    graphs = _files(live)
    if not everything:  # a worker's lease comes without its lead, and then not even the file
        graphs = {x["graph"]: graphs[x["graph"]] for x in leases if x["session"] and x["graph"] in graphs}
    operators, seated = {}, set()
    for lease in leases:
        g = graphs.setdefault(lease["graph"], _graph(lease["graph"]))
        _seat(g, lease, live)
        lead = (live.session(lease["session"], lease["harness"]) if lease["session"] else
                {"id": "", "name": "your lead", "harness": lease["harness"], "live": True, "state": "",
                 "pane": ""})
        # The session that recorded the grant runs the graph, while it is there; else its lead.
        by = live.session(lease["via"].partition(":")[2])
        boss = by if by["id"] and by["live"] else lead
        g.update(left=cl._left(lease["expires_at"], at), open=True,
                 lead=lead if lead["id"] != boss["id"] else None)
        operators.setdefault(boss["id"], dict(boss, graphs=[]))["graphs"].append(g)
        seated |= {boss["id"], lead["id"], *lease["workers"]}
    led = {id(g) for o in operators.values() for g in o["graphs"]}
    drawn = {n["pane"] for g in graphs.values() for n in g["nodes"]}
    for g in graphs.values():
        panes = {n["pane"] for n in g["nodes"] if n["live"] not in ("", "closed", "agent exited")}
        g["open"] = g["open"] or bool(panes) or g["needs_you"] or bool(g["error"])
        seated |= {s for p in panes for s in live.inside.get(p, ())}
        g["nodes"] = _shape(g["nodes"], g.pop("edges"))
    free = Counter()
    if everything:
        rest = [live.session(s) for s in (live.alive | {x for v in live.inside.values() for x in v}) - seated]
        free.update((s["name"], s["harness"], s["state"], s["pane"]) for s in rest)
        free.update((p, h, live.pane(p), p) for p, h in live.unlisted() if p not in drawn)
    return {"at": int(time.time()), "error": error, "all": everything,
            "operators": sorted(operators.values(), key=lambda o: (not o["live"], o["name"])),
            "unled": [g for g in graphs.values() if id(g) not in led],
            "free": [{"name": n, "harness": h, "state": s, "pane": p, "count": c}
                     for (n, h, s, p), c in sorted(free.items())]}


# ── drawing ─────────────────────────────────────────────────────────────────────────

def _draw(items, width, before=""):
    """[(text, colour, children)] as `tree` draws it. Long text wraps inside its branch."""
    for i, (text, colour, children) in enumerate(items):
        last = i == len(items) - 1
        under = before + ("    " if last else "│   ")
        room = max(20, width - len(under))
        for n, part in enumerate(textwrap.wrap(cl._printable(text), room, break_on_hyphens=False) or [""]):
            yield (before + ("└── " if last else "├── ") if n == 0
                   else under + ("│ " if children else "  ")), part, colour
        yield from _draw(children, width, under)


def _node_item(n):
    after = f"after {', '.join(n['after'])}" if n["after"] else ""
    gone = n["live"] in ("closed", "agent exited") and n["doing"] != "done"
    colour = ("yellow" if n["needs_you"] else "red" if gone
              else "green" if n["live"] == "working" else "dim" if n["doing"] == "done" else "")
    state = n["live"] or (n["role"] if n["role"] != n["id"] else "")
    text = " · ".join(x for x in (n["id"], state, n["doing"], after, n["pane"]) if x)
    return text, colour, [_node_item(c) for c in n["children"]]


def _who(s):
    pane = f" · {s['pane']}" if s["pane"] not in ("", s["name"]) else ""
    return f"{s['name']} [{s['harness'] or '?'}] {s['state']}".rstrip() + pane


def _graph_item(g):
    age = f"written {cc._fmt_age(max(0, int(time.time()) - g['updated']))} ago" if g["updated"] else ""
    head = " · ".join(x for x in (g["name"], g["left"] and f"{g['left']} left", age, g["error"]) if x)
    kids = [_node_item(n) for n in g["nodes"]]
    if g["lead"]:
        kids.insert(0, ("lead: " + _who(g["lead"]), "" if g["lead"]["live"] else "red", []))
    return head, "red" if g["error"] else "yellow" if g["needs_you"] else "", kids


def render(report, width, colour, closed=False):
    paint = cc._C if colour else dict.fromkeys(cc._C, "")
    still = [g for g in report["unled"] if g["open"] or closed]
    ended = [g["name"] for g in report["unled"] if not (g["open"] or closed)]
    parts = [("operators", [(_who(o), "" if o["live"] else "red", [_graph_item(g) for g in o["graphs"]])
                            for o in report["operators"]]),
             ("graphs with no operator on record", [_graph_item(g) for g in still]),
             ("live sessions in no graph", [
                 (_who(s) + (f" ×{s['count']}" if s["count"] > 1 else ""), "dim", [])
                 for s in report["free"]])]
    out = []
    if report["error"]:
        out += [f"{paint['red']}LEAD state error: {cl._printable(report['error'])}{paint['reset']}", ""]
    for title, items in parts:
        if items:
            out.append(title)
            out += [f"{lines}{paint.get(c, '')}{text}{paint['reset'] if c else ''}"
                    for lines, text, c in _draw(items, width)]
            out.append("")
    if ended:
        out += textwrap.wrap(cl._printable("closed: " + ", ".join(ended) + " (--all shows them)"), width,
                             break_on_hyphens=False) + [""]
    if not report["all"]:
        out += textwrap.wrap("An agent session sees only its own graph; use a plain terminal to see all.",
                             width) + [""]
    elif not (report["operators"] or report["unled"]):
        out += ["no graphs", ""]
    return "\n".join(out)


def cmd(ns):
    conn = cc.init_concord(ns.db or None)
    try:
        report = build(conn)
    finally:
        conn.close()
    if ns.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        tty = sys.stdout.isatty()
        print(render(report, shutil.get_terminal_size((100, 24)).columns, tty, ns.all))
    return 4 if report["error"] else 0


def add_parser(sub):
    p = sub.add_parser("tree", help="live operators, the graphs they run and who works in each")
    p.add_argument("--all", action="store_true", help="also the graphs that are closed")
    p.add_argument("--json", action="store_true")
