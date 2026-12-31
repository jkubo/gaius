#!/usr/bin/env python3
"""Name the harness of old telemetry rows where the session id proves it. Changes nothing without --yes.

    PYTHON -m gaius.name_old_rows [--store DIR]            what would be named, what cannot be, the test rows
    PYTHON -m gaius.name_old_rows [--store DIR] --yes      copy the database, then do it
    PYTHON -m gaius.name_old_rows --undo FILE [--yes]      take exactly those names out again

--store DIR uses DIR/telemetry.db, and DIR/facts.db if there is one, instead of ~/.gaius.

What proves a name, all of it has to agree:
  file      a harness keeps a session with this id on this machine
  facts     facts.db says which harness's files the session was read from
  profile   the start hook saw Grok's spelling, or a random (version 4) id in any other: Codex counts its
            ids by time, so that is Claude
  id        ses_ and 26 characters is OpenCode's
  writer    turn_fuel and degradation_events only: every row without a name there was written by a scan
            of Claude's transcripts, the only writer that did not say so
Everything else stays without a name. A test row is one whose session id no harness could have made.
A row with no session id at all is a test's in enforcement_events, where every harness sends its id; in
prompt_events it can also be a `gaius inject` somebody typed. All are listed, never changed or deleted.

It works in small steps, so a live hook never waits long, and may be stopped and run again: then there
are two undo files and going back needs both, in any order. An undo file holds the keys of the rows, no
content, and stays right when new rows arrive. The copy stays beside the store until you delete it.
"""

import argparse
import os
import re
import shlex
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

from gaius.harness_names import FULL, OPENCODE, SHORT, _roots, of_session

KEYS = {"tool_events": "id", "prompt_events": "id", "enforcement_events": "id",
        "degradation_events": "id", "turn_fuel": "session_id, turn_index"}
CLAUDE_SCAN = ("turn_fuel", "degradation_events")
AGENTS = {"claude": "claude", "codex": "codex", "grok": "grok", "opencode": "opencode", "agy": "agy"}
STEP = 5000
PYTHON = shlex.quote(sys.executable)     # the system's python3 may have no gaius


def ro(path):
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=30)


def sources(conn, facts):
    """{session id: {harness: what says so}}, from everything but the row itself."""
    says = defaultdict(dict)
    for var, folder, kind, pattern in (
            ("CLAUDE_CONFIG_DIR", ".claude", "claude", "projects/*/*.jsonl"),
            ("GROK_HOME", ".grok", "grok", "sessions/*/*"),
            ("CODEX_HOME", ".codex", "codex", "sessions/*/*/*/rollout-*.jsonl"),
            ("CODEX_HOME", ".codex", "codex", "archived_sessions/rollout-*.jsonl")):
        for root in _roots(var, folder):
            for path in root.glob(pattern):
                sid = path.name.removesuffix(".jsonl")[-36:]
                if FULL.fullmatch(sid):
                    says[sid][kind] = "file"
    if facts and Path(facts).exists():
        db = ro(facts)
        for uuid, agent in db.execute("SELECT uuid, agent FROM sessions"):
            sid = (uuid or "")[-36:]
            if agent in AGENTS and FULL.fullmatch(sid):
                says[sid].setdefault(AGENTS[agent], "facts")
        db.close()
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'session_profiles'").fetchone():
        for sid, harness in conn.execute("SELECT session_id, harness FROM session_profiles WHERE source = 'hook'"):
            if FULL.fullmatch(sid or "") and (harness == "grok" or harness == "claude" and sid[14] == "4"):
                says[sid].setdefault(harness, "profile")
    return says


def judge(table, sid, says):
    """(harness or "", why) for the rows of one session."""
    if not sid:
        return "", "no id"
    if OPENCODE.fullmatch(sid):
        return "opencode", "id"
    if table in CLAUDE_SCAN:
        return ("", "contradiction") if set(says.get(sid, ())) - {"claude"} else ("claude", "writer")
    if FULL.fullmatch(sid):
        found = says.get(sid, {})
        if len(found) == 1:
            return next(iter(found.items()))
        return "", "contradiction" if found else "no proof"
    if SHORT.fullmatch(sid):
        name = of_session(sid)
        return name, "file" if name else "no proof"
    return "", "test"


def plan(conn, says):
    """{table: {session id: (harness, why, rows)}} for every row without a name."""
    out = {}
    for table in KEYS:
        columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
        if "harness" not in columns:
            continue
        hook = " AND source = 'hook'" if table == "tool_events" else ""     # the MCP server has no session id
        out[table] = {sid: (*judge(table, sid, says), n) for sid, n in conn.execute(
            f"SELECT coalesce(session_id, ''), count(*) FROM {table} WHERE harness IS NULL{hook} GROUP BY 1")}
    return out


def show(conn, todo):
    for table, sids in todo.items():
        total = conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        count = Counter()
        for harness, why, n in sids.values():
            count[harness or "-", why] += n
        print(f"{table}: {total:,} rows, {sum(count.values()):,} without a name")
        for (harness, why), n in sorted(count.items(), key=lambda x: -x[1]):
            label = {"test": "test rows, listed below",
                     "no id": "no session id: tests" + (", or typed by hand" if table == "prompt_events" else ""), "no proof": "stay without a name: no proof",
                     "contradiction": "stay without a name: two harnesses claim the id"}.get(why)
            print(f"  {n:>9,}  {label or f'{harness} (by {why})'}")
    print("test rows, by session id:")
    for table, sids in todo.items():
        tests = Counter()
        for sid, (_, why, n) in sids.items():
            if why == "test":
                tests[re.sub(r"[0-9a-f]{6,}", "#", sid)[:20]] += n
        if tests:
            print(f"  {table} {sum(tests.values()):,}: " + ", ".join(f"{k} {n:,}" for k, n in tests.most_common(12))
                  + (f" and {len(tests) - 12} more ids" if len(tests) > 12 else ""))


def private(path):
    os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600))
    return path


def apply(conn, path, todo):
    stamp = time.strftime("%Y%m%d-%H%M%S")
    size, free = path.stat().st_size, os.statvfs(path.parent)
    if free.f_bavail * free.f_frsize < 2 * size:
        raise SystemExit(f"nothing changed: no room for a copy of {size / 1e9:.1f} GB beside {path}")
    copy = private(path.with_name(f"{path.name}.before-names-{stamp}"))
    target = sqlite3.connect(copy)
    conn.backup(target)
    ok = target.execute("PRAGMA quick_check").fetchone()[0]
    target.close()
    if ok != "ok":
        raise SystemExit(f"nothing changed: the copy {copy} is damaged")
    print(f"copy: {copy}")
    undo = private(path.with_name(f"{path.name}.names-undo-{stamp}"))
    conn.execute("ATTACH ? AS undo", (str(undo),))
    conn.execute("CREATE TABLE undo.origin (path TEXT)")
    conn.execute("INSERT INTO undo.origin VALUES (?)", (str(path),))
    conn.execute("CREATE TEMP TABLE names (tbl TEXT, sid TEXT, harness TEXT, PRIMARY KEY (tbl, sid))")
    for table, sids in todo.items():
        conn.executemany("INSERT INTO names VALUES (?, ?, ?)", [(table, s, v[0]) for s, v in sids.items() if v[0]])
        conn.execute(f"CREATE TABLE undo.{table} AS SELECT {KEYS[table]}, harness FROM main.{table} WHERE 0")
    conn.commit()
    print(f"undo: {PYTHON} -m gaius.name_old_rows --undo {shlex.quote(str(undo))} --yes")
    for table in todo:
        keys, done = KEYS[table], 0
        hook = " AND t.source = 'hook'" if table == "tool_events" else ""
        last = conn.execute(f"SELECT coalesce(max(rowid), 0) FROM main.{table}").fetchone()[0]
        for low in range(0, last + 1, STEP):
            span = f"rowid > {low - 1} AND rowid <= {low + STEP - 1}"
            which = f"t.{span} AND t.harness IS NULL{hook}".replace("AND rowid", "AND t.rowid")
            picked = ", ".join("t." + k for k in keys.split(", "))
            # The keys go to disk before the names do: stopped in between, undo has too much, never too little.
            conn.execute(f"INSERT INTO undo.{table} SELECT {picked}, n.harness FROM main.{table} t "
                         f"JOIN names n ON n.tbl = ? AND n.sid = t.session_id WHERE {which}", (table,))
            conn.commit()
            done += conn.execute(
                f"UPDATE main.{table} AS t SET harness = (SELECT harness FROM names WHERE tbl = ? AND sid = t.session_id) "
                f"WHERE {which} AND EXISTS (SELECT 1 FROM names WHERE tbl = ? AND sid = t.session_id)",
                (table, table)).rowcount
            conn.commit()
        print(f"named in {table}: {done:,}")


def take_out(file, yes):
    db = ro(file)
    path = Path(db.execute("SELECT path FROM origin").fetchone()[0])
    tables = [t for t in KEYS if db.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (t,)).fetchone()]
    db.close()
    conn = sqlite3.connect(path.resolve().as_uri() + ("?mode=rw" if yes else "?mode=ro"), uri=True, timeout=30)
    conn.execute("ATTACH ? AS undo", (Path(file).resolve().as_uri() + "?mode=ro",))
    for table in tables:
        keys = KEYS[table].split(", ")
        same = " AND ".join(f"t.{k} = u.{k}" for k in keys)
        last = conn.execute(f"SELECT coalesce(max(rowid), 0) FROM undo.{table}").fetchone()[0]
        count = 0
        for low in range(0, last + 1, STEP):
            rows = f"FROM undo.{table} u JOIN main.{table} t ON {same} AND t.harness = u.harness WHERE u.rowid > {low} AND u.rowid <= {low + STEP}"
            if yes:
                count += conn.execute(f"UPDATE main.{table} SET harness = NULL WHERE rowid IN (SELECT t.rowid {rows})").rowcount
                conn.commit()
            else:
                count += conn.execute(f"SELECT count(*) {rows}").fetchone()[0]
        print(f"{'taken out of' if yes else 'would take out of'} {table}: {count:,}")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="gaius.name_old_rows", description=__doc__.replace("PYTHON", PYTHON),
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--store", metavar="DIR", default=str(Path.home() / ".gaius"))
    parser.add_argument("--undo", metavar="FILE")
    parser.add_argument("--yes", action="store_true")
    ns = parser.parse_args(argv)
    try:
        if ns.undo:
            take_out(ns.undo, ns.yes)
        else:
            path, live = Path(ns.store) / "telemetry.db", Path.home() / ".gaius"
            facts = Path(ns.store) / "facts.db"
            conn = sqlite3.connect(path.resolve().as_uri() + ("?mode=rw" if ns.yes else "?mode=ro"), uri=True, timeout=30)
            todo = plan(conn, sources(conn, facts if facts.exists() else live / "facts.db"))
            show(conn, todo)
            if ns.yes:
                apply(conn, path.resolve(), todo)
        if not ns.yes:
            print("nothing was changed; --yes does it")
    except (sqlite3.Error, OSError) as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
