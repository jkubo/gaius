"""gaius.concord_lead — who leads which session graph, on the operator's word.

A session graph is a few sessions working on one thing. One of them, the lead, runs it and holds
a lease from the operator: one graph, limited in time, never renewed by itself. Workers get a
seat, which is a label. Neither is permission for anything: every existing gate still applies.

lead_events is append-only and replayed through _apply. A row that is not a legal step, or whose
hash does not fit, makes the whole history untrusted and nobody a lead: a later row never quietly
wins over an earlier one. All of this is cooperative. Any process of the same user can edit the
DB or invent a quote; the record only makes that visible.
"""
import hashlib
import json
import os
import re
import secrets
import sys
from datetime import timedelta

from gaius import concord as cc
from gaius.harness_names import AGENT_ENV

MAX_LEASE = timedelta(days=7)
GRAPH_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
MESSAGE_KINDS = ("notice", "ask", "answer", "handoff", "stop")
MESSAGE_LABELS = ("leads", "workers")  # not "public": only the operator clears text for that

# Harnesses allowed in a graph (absent = any), and graphs that must never share a session,
# not even one after the other. Checked when a row is written, not on replay, so changing
# a rule cannot make old history illegal.
GRAPH_HARNESSES = {}
OPPOSED = ()


class Refused(Exception):
    """Understood, and not allowed."""


class StateError(Exception):
    """The stored history cannot be trusted."""


# ── state ───────────────────────────────────────────────────────────────────────────

def _active(lease, at):
    return not lease["revoked_at"] and at < lease["expires_at"]


def _seated(leases, sid, at):
    return any(_active(x, at) and (sid == x["session"] or sid in x["workers"]) for x in leases)


def _need(ok, why):
    if not ok:
        raise Refused(why)


def _apply(leases, event, at, d):
    """One step of the state machine; raises Refused when it is not legal at that moment."""
    if event == "refused":
        return
    lease = next((x for x in leases if x["id"] == d["lease_id"]), None)
    if event in ("grant", "seat"):
        _need(d["quote"].strip() and d["where"].strip(),
              "needs the operator's own words (--quote) and where they were said (--where)")
        # Not which graph: the one asking may not be meant to know.
        _need(not _seated(leases, d["session"], at), f"{d['session']} already has a seat")
    if event == "grant":
        _need(lease is None, "lease id reused")
        _need(GRAPH_RE.fullmatch(d["graph"]), f"not a graph name: {d['graph']!r}")
        _need(not any(x["graph"] == d["graph"] and _active(x, at) for x in leases),
              f"{d['graph']} already has a lead")
        start, end = cc._parse_ts(at), cc._parse_ts(d["expires_at"])
        _need(start < end <= start + MAX_LEASE, f"a lease lasts at most {MAX_LEASE.days} days")
        _need(not d.get("successor") or d["successor"] != d["session"], "a lead cannot succeed itself")
        leases.append({"id": d["lease_id"], "graph": d["graph"], "session": d["session"],
                       "successor": d.get("successor", ""),
                       "harness": d["harness"], "granted_at": at, "expires_at": d["expires_at"],
                       "revoked_at": "", "quote": d["quote"], "where": d["where"],
                       "via": d.get("via", ""),
                       "workers": {}, "served": {d["session"]}, "sent": []})
        return
    _need(lease is not None and _active(lease, at), "that graph has no active lead")
    if event == "handoff":
        _need(d["from"] == lease["session"] and d["session"] and d["session"] == lease["successor"],
              "only the named successor may take this lease")
        _need(not _seated(leases, d["session"], at), "successor already has a seat")
        lease.update(session=d["session"], harness=d["harness"], successor="")
        lease["served"].add(d["session"])
    elif event == "seat":
        lease["workers"][d["session"]] = {"harness": d["harness"], "node": d["node"]}
        lease["served"].add(d["session"])
    elif event == "unseat":
        _need(d["session"] in lease["workers"], f"{d['session']} has no worker seat there")
        del lease["workers"][d["session"]]
    elif event == "revoke":
        lease["revoked_at"] = at
    elif event == "message":  # its rules and limits are in concord_lead_msg, checked when sent
        _need(d["schema"] == 1 and d["kind"] in MESSAGE_KINDS and d["label"] in MESSAGE_LABELS,
              "unknown kind of message")
        lease["sent"].append(dict(d, at=at, graph=lease["graph"]))
    else:
        raise Refused(f"unknown event {event!r}")


def _hash(prev, seq, at, event, data):
    return hashlib.sha256("\n".join((prev, str(seq), at, event, data)).encode()).hexdigest()


def load(conn):
    """(leases, last seq, last time, last hash). Raises StateError on any row that does not fit."""
    leases, seq, last_at, prev = [], 0, "", ""
    for n, at, event, data, digest in conn.execute(
            "SELECT seq, at, event, data, hash FROM lead_events ORDER BY seq"):
        try:
            _need(n == seq + 1, "rows are missing before it")
            _need(at >= last_at, "its time is earlier than the row before it")
            _need(digest == _hash(prev, n, at, event, data), "it was changed after it was written")
            _apply(leases, event, at, json.loads(data))
        except Exception as e:  # a malformed row is as untrusted as an illegal one
            raise StateError(f"lead history row {n}: {e}") from None
        seq, last_at, prev = n, at, digest
    return leases, seq, last_at, prev


def _harness_rules(leases, graph, session, harness):
    allowed = GRAPH_HARNESSES.get(graph)
    _need(not allowed or harness in allowed,
          f"{graph} takes only {', '.join(allowed or ())} sessions, this one is {harness or '?'}")
    if graph in OPPOSED:
        for lease in leases:
            _need(lease["graph"] == graph or lease["graph"] not in OPPOSED
                  or session not in lease["served"],
                  f"{session} has served the other side; use a fresh session")


def write(conn, build):
    """Append the events build(leases, now) returns, all or none. A refusal is recorded too."""
    conn.commit()
    conn.execute("BEGIN IMMEDIATE")  # replay, check and append are one step for two writers
    try:
        leases, seq, last_at, prev = load(conn)
        at = max(cc._utcnow(), last_at)  # a clock that steps back must not break the order
        refusal = None
        try:
            rows = build(leases, at)
            for event, d in rows:
                if event in ("grant", "seat", "handoff"):
                    graph = d.get("graph") or next(
                        x["graph"] for x in leases if x["id"] == d["lease_id"])
                    _harness_rules(leases, graph, d["session"], d["harness"])
                _apply(leases, event, at, d)
        except Refused as e:
            refusal, rows = e, [("refused", {"why": str(e)})]
        sid, harness, _ = caller()
        for event, d in rows:
            seq += 1
            data = json.dumps(dict(d, via=f"{harness or 'terminal'}:{sid}"), sort_keys=True)
            digest = _hash(prev, seq, at, event, data)
            conn.execute("INSERT INTO lead_events (seq, at, event, data, hash) VALUES (?,?,?,?,?)",
                         (seq, at, event, data, digest))
            prev = digest
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    if refusal:
        raise refusal
    return leases


# ── who is asking, and what they may see ────────────────────────────────────────────

def caller():
    """(session id, harness, is_operator). The operator is a shell with no agent above it and
    no agent variables in it. Anything doubtful counts as an agent, which only shows it less."""
    harness = ""
    for pid in cc._ppid_chain()[1:]:
        try:
            with open(f"/proc/{pid}/comm") as fh:
                comm = fh.read().strip()
        except OSError:
            continue
        harness = cc._harness_kind(comm)
        if harness:
            break
    if harness == "opencode":  # without an id it has no name: a parent's would be wrong
        return os.environ.get("OPENCODE_SESSION_ID", ""), harness, False
    if not harness and not any(os.environ.get(k) for k in AGENT_ENV):
        return "", "", True
    sid = cc._self_session()[0]
    return sid, harness or cc._harness_of(sid), False


def _left(expires_at, at):
    sec = max(0, int((cc._parse_ts(expires_at) - cc._parse_ts(at)).total_seconds()))
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    return f"{d}d{h:02d}h" if d else f"{h}h{m:02d}m" if h else f"{m}m" if m else f"{sec}s"


def visible(leases):
    """Leases the caller may see: the operator all, a lead its own graph, a worker its own seat."""
    sid, _, operator = caller()
    if operator:
        return leases
    out = []
    for lease in leases:
        if lease["session"] == sid:
            out.append(lease)
        elif sid in lease["workers"]:
            # The quote may name other sessions or what they work on.
            out.append(dict(lease, session="", successor="", quote="", where="", via="",
                            workers={sid: lease["workers"][sid]}))
    return out


def labels(conn):
    """{session id: label} for the roster, limited to what the caller may see."""
    leases, *_ = load(conn)
    at = cc._utcnow()
    out = {}
    for lease in visible(leases):  # oldest first, so a newer seat replaces "expired"
        if _active(lease, at):
            out.update({w: f"worker:{lease['graph']}" for w in lease["workers"]})
            out[lease["session"]] = f"LEAD:{lease['graph']} {_left(lease['expires_at'], at)}"
        elif not lease["revoked_at"]:
            out[lease["session"]] = "LEAD expired"
        else:
            out.pop(lease["session"], None)
    out.pop("", None)
    return out


def sides(leases, sid):
    """The opposed graphs this session ever served; "*" is everybody. A lease ends, and what the
    session learned does not."""
    return {x["graph"] for x in leases if x["graph"] in OPPOSED and (sid == "*" or sid in x["served"])}


def mail_block(conn, sender, to):
    """Why this session may not send that ordinary mail, or "". A seat on one side of an exercise
    writes only inside its own graph, and never to a session that served the other side. One
    wording for both, because the reason itself would say who is on the other side."""
    if not OPPOSED:
        return ""
    try:
        leases, *_ = load(conn)
    except StateError:
        return ""  # everyone else's mail does not wait for the repair
    at = cc._utcnow()
    seat = next((x for x in leases if x["graph"] in OPPOSED and _active(x, at)
                 and (sender == x["session"] or sender in x["workers"])), None)
    if seat:
        ok = to == seat["session"] or to in seat["workers"]
    else:
        mine = sides(leases, sender)
        ok = not mine or sides(leases, to) <= mine
    return "" if ok else "this session cannot write to that one. Tell the operator instead"


# ── commands ────────────────────────────────────────────────────────────────────────

def _printable(text):
    return "".join(c if c.isprintable() else c.encode("unicode_escape").decode() for c in text)


def _duration(text):
    m = re.fullmatch(r"([1-9][0-9]{0,4})([mhd])", text)
    _need(m, f"not a length of time: {text!r} (use 30m, 12h or 1d)")
    return timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[m[2]]: int(m[1])})


def _find(who):
    """A live session as (id, name, harness): 'me', a roster name, or an id prefix."""
    if who == "me":
        sid, harness, _ = caller()
        _need(sid and not sid.startswith("shell-"), "this shell does not know its own session id")
        return sid, sid[:12], harness
    _need(who not in ("*", "all"), "name one session")
    try:
        return cc._resolve_recipient(who, "")[:3]
    except ValueError as e:
        raise Refused(str(e)) from None


def _graph_lease(leases, graph, at):
    lease = next((x for x in leases if x["graph"] == graph and _active(x, at)), None)
    _need(lease, f"{graph} has no active lead")
    return lease


def _seat_event(lease_id, spec, quote, where):
    who, _, node = spec.partition("=")
    sid, _, harness = _find(who)
    return ("seat", {"lease_id": lease_id, "session": sid, "harness": harness, "node": node,
                     "quote": quote, "where": where})


def _grant(ns):
    def build(_leases, at):
        sid, _, harness = _find(ns.session)
        lid = "ld-" + secrets.token_hex(4)
        end = (cc._parse_ts(at) + min(_duration(ns.length), timedelta(days=3650))).strftime(
            "%Y-%m-%dT%H:%M:%S.%fZ")
        successor = _find(ns.successor)[0] if ns.successor else ""
        return [("grant", {"lease_id": lid, "graph": ns.graph, "session": sid, "harness": harness,
                           "successor": successor,
                           "expires_at": end, "quote": ns.quote, "where": ns.where})
                ] + [_seat_event(lid, w, ns.quote, ns.where) for w in ns.worker]
    return build


def _handoff(ns):
    def build(leases, at):
        lease = _graph_lease(leases, ns.graph, at)
        sid, _, operator = caller()
        _need(operator or sid == lease["session"], "only the lead or operator may hand off")
        _need(lease["successor"], "no successor named at grant time")
        target, _, harness = _find(lease["successor"])
        return [("handoff", {"lease_id": lease["id"], "from": lease["session"],
                             "session": target, "harness": harness})]
    return build


def _seat(ns):
    return lambda leases, at: [_seat_event(_graph_lease(leases, ns.graph, at)["id"], ns.session,
                                           ns.quote, ns.where)]


def _unseat(ns):
    def build(leases, at):
        lease = _graph_lease(leases, ns.graph, at)
        # Matched against the seats, not the roster: the session may be long closed.
        hits = [w for w in lease["workers"]
                if w == ns.session or (len(ns.session) >= 6 and w.startswith(ns.session))]
        _need(len(hits) < 2, f"'{ns.session}' matches {len(hits)} workers")
        sid = hits[0] if hits else _find(ns.session)[0]
        return [("unseat", {"lease_id": lease["id"], "session": sid})]
    return build


def _revoke(ns):
    return lambda leases, at: [("revoke", {"lease_id": _graph_lease(leases, ns.graph, at)["id"],
                                           "reason": ns.reason})]


def _list(conn, ns):
    leases, *_ = load(conn)
    at = cc._utcnow()
    operator = caller()[2]
    shown = [x for x in visible(leases) if _active(x, at)]
    if ns.json:
        print(json.dumps([{k: v for k, v in x.items() if k not in ("served", "sent")}
                          for x in shown], indent=2))
        return 0
    names = {j.get("sessionId"): j.get("name") for j in cc._read_registry()}
    for x in shown:
        lead = _printable(names.get(x["session"]) or x["session"] or "(your lead)")
        print(f"  {x['graph']:<16} {_left(x['expires_at'], at):>7} left  "
              f"[{x['harness']}] {lead}")
        for w, seat in x["workers"].items():
            node = f"  ({_printable(seat['node'])})" if seat["node"] else ""
            print(f"      worker [{seat['harness']}] {_printable(names.get(w) or w)}{node}")
        if x["session"]:
            if x.get("successor"):
                print(f"      successor: {_printable(x['successor'])}")
            print(f"      granted on: \"{_printable(x['quote'])}\" ({_printable(x['where'])})")
    if not shown:
        print("  no active leads" if operator else "  no active seat for this session")
    if not operator:
        print("  (an agent session sees only its own graph; use a plain terminal to see all)")
    return 0


def cmd(ns):
    conn = cc.init_concord(ns.db or None)
    try:
        if ns.lsub == "list":
            return _list(conn, ns)
        if ns.lsub in ("send", "inbox"):
            from gaius import concord_lead_msg  # imports this module back
            return getattr(concord_lead_msg, ns.lsub)(conn, ns)
        write(conn, {"grant": _grant, "handoff": _handoff, "seat": _seat, "unseat": _unseat,
                     "revoke": _revoke}[ns.lsub](ns))
        done = {"grant": "lead granted", "handoff": "lead transferred",
                "seat": "worker seated", "unseat": "worker seat ended",
                "revoke": "lead ended"}[ns.lsub]
        print(f"{done}: {ns.graph}")
        return 0
    except Refused as e:
        print(f"refused: {_printable(str(e))}", file=sys.stderr)
        return 1
    except StateError as e:
        print(f"LEAD state error: {_printable(str(e))}. Nobody is a lead until the operator repairs "
              "it (docs/concord.md, Leads).", file=sys.stderr)
        return 4
    finally:
        conn.close()


def add_parser(sub):
    pl = sub.add_parser("lead", help="who leads which session graph (on the operator's word)")
    lsub = pl.add_subparsers(dest="lsub", required=True)

    def words(p):
        p.add_argument("--quote", required=True, help="the operator's own words granting this")
        p.add_argument("--where", required=True, help="where they said it (session, chat, time)")

    g = lsub.add_parser("grant", help="make a session the lead of a graph")
    g.add_argument("graph")
    g.add_argument("session", help="'me', a roster name, or an id prefix (6+)")
    g.add_argument("--worker", action="append", default=[], metavar="SESSION[=NODE]",
                   help="also seat this worker; repeat for more")
    g.add_argument("--for", dest="length", default="3d", help="30m, 12h, 3d (default), up to 7d")
    g.add_argument("--successor", help="operator-named session for one handoff within this lease")
    words(g)
    h = lsub.add_parser("handoff", help="transfer the remaining lease to its named successor")
    h.add_argument("graph")
    s = lsub.add_parser("seat", help="seat a worker the operator named")
    s.add_argument("graph")
    s.add_argument("session", metavar="SESSION[=NODE]")
    words(s)
    u = lsub.add_parser("unseat", help="end one worker's seat")
    u.add_argument("graph")
    u.add_argument("session")
    r = lsub.add_parser("revoke", help="end a graph's lead, and its workers' seats with it")
    r.add_argument("graph")
    r.add_argument("--reason", default="")
    ls = lsub.add_parser("list", help="active leads and their workers")
    ls.add_argument("--json", action="store_true")
    from gaius import concord_lead_msg
    concord_lead_msg.add_parser(lsub)
