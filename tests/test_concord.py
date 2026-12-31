"""Tests for gaius.concord — claim-overlap advisory + the core claim invariant it must
not weaken. Added 2026-07-17 with the overlap-warning feature (the P0 shipped with no
direct concord unit tests). Born from a real session collision: subsystem:linstor-drbd
vs subsystem:ansible-linstor-registration never collided on the exact-match UNIQUE index."""
import argparse
import json
import os
import time

import pytest

import gaius.concord as cc


@pytest.fixture(autouse=True)
def _isolated_harness(monkeypatch):
    # Claimed registries and harness environment in this suite are simulated.
    # A real Codex ancestor overrides those fixtures via /proc on the host.
    # test_concord_msg covers actual harness resolution and pid-map precedence.
    monkeypatch.setattr(cc, "_nearest_harness", lambda chain=None: ("", []))


# ── _significant_tokens ──────────────────────────────────────────────────────────────

def test_significant_tokens_drops_prefix_keeps_meaningful():
    assert cc._significant_tokens("subsystem:ansible-linstor-registration") == {
        "ansible", "linstor", "registration"}


def test_significant_tokens_excludes_short_site_hw_tokens():
    # node keys are site/hardware tokens (<4 chars) → no fuzzy signal (exact-match only)
    assert cc._significant_tokens("node:r1-web-gpu-02") == set()
    assert cc._significant_tokens("node:r2-web-gpu-01") == set()


def test_significant_tokens_excludes_generic_stopwords():
    assert cc._significant_tokens("subsystem:drbd-recovery-decision") == {"drbd"}


# ── _overlapping_claims ──────────────────────────────────────────────────────────────

def test_overlap_detects_shared_token():
    active = [{"resource": "subsystem:linstor-drbd", "session_id": "A", "holder": "sessA"}]
    ov = cc._overlapping_claims(active, "subsystem:ansible-linstor-registration", "B")
    assert len(ov) == 1
    assert ov[0]["resource"] == "subsystem:linstor-drbd"
    assert ov[0]["shared"] == ["linstor"]


def test_overlap_no_false_positive_on_unrelated():
    active = [{"resource": "node:r1-web-gpu-02", "session_id": "A"}]
    assert cc._overlapping_claims(active, "subsystem:storage", "B") == []


def test_overlap_excludes_own_session_and_exact_resource():
    active = [{"resource": "subsystem:linstor-drbd", "session_id": "A"},
              {"resource": "subsystem:linstor-x", "session_id": "A"}]
    # requesting the exact resource, held by our own session A → nothing to warn about
    assert cc._overlapping_claims(active, "subsystem:linstor-drbd", "A") == []


def test_overlap_empty_when_requester_has_no_signal():
    active = [{"resource": "subsystem:linstor-drbd", "session_id": "A"}]
    assert cc._overlapping_claims(active, "node:r2-web-gpu-01", "B") == []


# ── integration against a real (temp) DB ─────────────────────────────────────────────

def test_claim_overlap_integration(tmp_path):
    conn = cc.init_concord(str(tmp_path / "c.db"))
    won, _ = cc._try_claim(conn, "subsystem:linstor-drbd", "A", 0, "sessA", "", 3600)
    assert won
    won, _ = cc._try_claim(conn, "subsystem:ansible-linstor-registration", "B", 0, "sessB", "", 3600)
    assert won  # different name → wins the atomic claim
    ov = cc._overlapping_claims(
        cc._active_claims(conn), "subsystem:ansible-linstor-registration", "B")
    assert any(o["resource"] == "subsystem:linstor-drbd" and o["shared"] == ["linstor"]
               for o in ov)


def test_exact_match_still_blocks(tmp_path):
    """INVARIANT: the advisory overlap feature must NOT weaken the atomic single-winner
    UNIQUE index. Two sessions on the SAME resource → exactly one winner."""
    conn = cc.init_concord(str(tmp_path / "c.db"))
    won1, _ = cc._try_claim(conn, "subsystem:drbd", "A", 0, "sessA", "", 3600)
    won2, holder = cc._try_claim(conn, "subsystem:drbd", "B", 0, "sessB", "", 3600)
    assert won1 is True
    assert won2 is False
    assert holder["session_id"] == "A"


# ── claim lifecycle: renewal, TTL, dead-holder, real concurrency (added with OSS
#    inclusion, 2026-07-17 — same-day complement to the overlap tests above) ──────────

def test_reclaim_renews_for_same_session(tmp_path):
    conn = cc.init_concord(str(tmp_path / "c.db"))
    cc._try_claim(conn, "subsystem:db", "A", 0, "a", "first", 3600)
    won, _ = cc._try_claim(conn, "subsystem:db", "A", 0, "a", "renewed", 3600)
    assert won
    active = cc._active_claims(conn)
    assert len(active) == 1 and active[0]["note"] == "renewed"


def test_expired_ttl_is_reclaimable(tmp_path):
    # NB: ttl_sec=0 means "no expiry" (falsy skips the TTL check) — so expire a real
    # ttl by backdating the claim instead of sleeping.
    conn = cc.init_concord(str(tmp_path / "c.db"))
    cc._try_claim(conn, "subsystem:db", "A", 0, "a", "", 1)
    conn.execute("UPDATE claims SET created_at='2026-01-01T00:00:00.000000Z' "
                 "WHERE resource='subsystem:db' AND released_at IS NULL")
    conn.commit()
    won, _ = cc._try_claim(conn, "subsystem:db", "B", 0, "b", "", 3600)
    assert won


def test_dead_holder_is_reclaimable(tmp_path):
    conn = cc.init_concord(str(tmp_path / "c.db"))
    cc._try_claim(conn, "subsystem:db", "ghost", 999999, "ghost", "", 999999)
    won, _ = cc._try_claim(conn, "subsystem:db", "B", 0, "b", "", 3600)
    assert won


def test_concurrent_claims_exactly_one_winner(tmp_path):
    import threading
    db = str(tmp_path / "race.db")
    cc.init_concord(db).close()
    wins = []

    def worker(i):
        conn = cc.init_concord(db)  # one connection per thread
        won, _ = cc._try_claim(conn, "race:lock", f"sess-{i}", 0, str(i), "", 3600)
        if won:
            wins.append(i)
        conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(wins) == 1


# ── pool: atomic take + dead-taker reap ──────────────────────────────────────────────

def test_pool_take_single_winner_and_dead_reap(tmp_path):
    conn = cc.init_concord(str(tmp_path / "c.db"))
    conn.execute("INSERT INTO pool_tasks (title, status, created_at) VALUES ('t1','open',?)",
                 (cc._utcnow(),))
    conn.commit()
    cur = conn.execute(
        "UPDATE pool_tasks SET status='taken', taken_by='a', taken_pid=999999, taken_at=? "
        "WHERE id=1 AND status='open'", (cc._utcnow(),))
    assert cur.rowcount == 1
    cur2 = conn.execute(
        "UPDATE pool_tasks SET status='taken', taken_by='b', taken_at=? "
        "WHERE id=1 AND status='open'", (cc._utcnow(),))
    assert cur2.rowcount == 0  # second take loses
    conn.commit()
    assert cc._reap_pool(conn) == 1  # dead taker → task returns to the pool
    assert conn.execute("SELECT status FROM pool_tasks WHERE id=1").fetchone()[0] == "open"


# ── pool leases: a take is bound to the session and expires unless renewed (2026-10-25,
#    the local half of agent-orchestrator #255 §4.4). Before this a pid-0 take never reaped. ─

_PAST = "2026-01-01T00:00:00.000000Z"


def _pool(tmp_path, *titles):
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    for t in titles:
        conn.execute("INSERT INTO pool_tasks (title, status, created_at) VALUES (?,'open',?)",
                     (t, cc._utcnow()))
    conn.commit()
    return db, conn


def _status(conn, tid):
    return conn.execute("SELECT status FROM pool_tasks WHERE id=?", (tid,)).fetchone()[0]


def _findings_by(conn, author):
    return [r[0] for r in conn.execute(
        "SELECT summary FROM findings WHERE session_id=?", (author,))]


def test_take_binds_session_and_live_lease_survives_reap(tmp_path):
    _, conn = _pool(tmp_path, "soak readout")
    assert cc._task_take(conn, 1, "A", 0, "a") is True
    assert cc._task_take(conn, 1, "B", 0, "b") is False
    mine = cc._task_mine(conn, "A")
    assert [t["id"] for t in mine] == [1] and mine[0]["lease_until"] > cc._utcnow()
    assert cc._task_mine(conn, "B") == []
    assert cc._reap_pool(conn) == 0  # pid 0 is "unknown", the lease is live: keep it


def test_lapsed_lease_is_reclaimed_and_published(tmp_path):
    _, conn = _pool(tmp_path, "soak readout")
    cc._task_take(conn, 1, "A", 0, "a")
    conn.execute("UPDATE pool_tasks SET lease_until=? WHERE id=1", (_PAST,))
    conn.commit()
    assert cc._reap_pool(conn) == 1
    assert _status(conn, 1) == "open"
    assert cc._task_mine(conn, "A") == []
    [summary] = _findings_by(conn, cc.TASK_REAPER_SID)
    assert "#1 soak readout" in summary and "lease lapsed" in summary


def test_renew_extends_only_the_callers_leases(tmp_path):
    _, conn = _pool(tmp_path, "mine", "theirs")
    cc._task_take(conn, 1, "A", 0, "a")
    cc._task_take(conn, 2, "B", 0, "b")
    conn.execute("UPDATE pool_tasks SET lease_until=?", (_PAST,))
    conn.commit()
    assert cc._task_renew(conn, "A") == 1
    assert cc._task_renew(conn, "") == 0
    assert cc._reap_pool(conn) == 1
    assert (_status(conn, 1), _status(conn, 2)) == ("taken", "open")


def test_release_is_holder_only_and_records_the_reason(tmp_path):
    _, conn = _pool(tmp_path, "t1")
    cc._task_take(conn, 1, "A", 0, "a")
    assert cc._task_release(conn, 1, "not mine", "B") is False
    assert cc._task_release(conn, 1, "handing to grokus", "A") is True
    row = conn.execute("SELECT status, detail, taken_sid FROM pool_tasks WHERE id=1").fetchone()
    assert row[0] == "open" and "[released: handing to grokus]" in row[1] and row[2] == ""


def test_end_session_releases_only_mine_with_one_finding(tmp_path):
    _, conn = _pool(tmp_path, "t1", "t2", "t3")
    cc._task_take(conn, 1, "A", 0, "a")
    cc._task_take(conn, 2, "A", 0, "a")
    cc._task_take(conn, 3, "B", 0, "b")
    released = cc._task_end_session(conn, "A", "session ended without closing it")
    assert [t["id"] for t in released] == [1, 2]
    assert [_status(conn, i) for i in (1, 2, 3)] == ["open", "open", "taken"]
    [summary] = _findings_by(conn, "A")
    assert "2 unclosed task(s)" in summary and "#1 t1" in summary and "#2 t2" in summary
    assert cc._task_end_session(conn, "A", "again") == []  # nothing held: no second finding
    assert len(_findings_by(conn, "A")) == 1


def test_session_start_names_held_tasks_and_prompt_renews(tmp_path, capsys):
    from datetime import datetime, timedelta, timezone
    db, conn = _pool(tmp_path, "soak readout")
    cc._task_take(conn, 1, "A", 0, "a")
    conn.close()
    out = _brief(db, "session-start", "A", capsys)  # e.g. after a compaction, same sid
    assert "YOU HOLD 1 pool task(s): #1 soak readout" in out
    assert "YOU HOLD" not in _brief(db, "session-start", "B", capsys)
    soon = datetime.now(timezone.utc) + timedelta(seconds=60)
    conn = cc.init_concord(db)
    conn.execute("UPDATE pool_tasks SET lease_until=? WHERE id=1",
                 (soon.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),))
    conn.commit()
    conn.close()
    _brief(db, "prompt", "A", capsys)  # the heartbeat
    conn = cc.init_concord(db)
    hour = (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    assert cc._task_mine(conn, "A")[0]["lease_until"] > hour


def test_lease_migration_is_idempotent_and_backfills_legacy_takes(tmp_path):
    import sqlite3
    db = str(tmp_path / "old.db")
    old = sqlite3.connect(db)  # the pre-2026-10-25 table: no taken_sid, no lease_until
    old.execute("CREATE TABLE pool_tasks (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT "
                "NOT NULL, detail TEXT DEFAULT '', resource TEXT DEFAULT '', status TEXT NOT "
                "NULL DEFAULT 'open', created_by TEXT DEFAULT '', taken_by TEXT DEFAULT '', "
                "taken_pid INTEGER DEFAULT 0, created_at TEXT NOT NULL, taken_at TEXT DEFAULT "
                "'', done_at TEXT DEFAULT '')")
    old.execute("INSERT INTO pool_tasks (title, status, taken_pid, created_at) "
                "VALUES ('legacy take', 'taken', 0, ?)", (cc._utcnow(),))
    old.commit()
    old.close()
    conn = cc.init_concord(db)
    conn.close()
    conn = cc.init_concord(db)  # second init: no duplicate-column error
    cols = [r[1] for r in conn.execute("PRAGMA table_info(pool_tasks)")]
    assert cols.count("taken_sid") == 1 and cols.count("lease_until") == 1
    lease = conn.execute("SELECT lease_until FROM pool_tasks WHERE id=1").fetchone()[0]
    assert lease > cc._utcnow()  # the pid-0 legacy take now has a clock
    assert cols.count("remote_key") == 1 and cols.count("external_key") == 1
    assert conn.execute("SELECT COUNT(*) FROM pool_pending").fetchone()[0] == 0


def test_a_call_left_in_the_old_single_slot_moves_to_the_queue(tmp_path):
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    conn.execute("ALTER TABLE pool_tasks ADD COLUMN remote_pending TEXT DEFAULT ''")
    conn.execute("INSERT INTO pool_tasks (title, status, created_at, remote_pending) VALUES "
                 "('t', 'done', ?, ?)", (cc._utcnow(), json.dumps(
                     {"op": "complete", "sid": "A", "text": "ev"})))
    conn.commit()
    conn.close()
    conn = cc.init_concord(db)
    assert _pending(conn, 1) == [{"op": "complete", "sid": "A", "text": "ev"}]
    assert conn.execute("SELECT remote_pending FROM pool_tasks").fetchone()[0] == ""
    conn.close()
    assert _pending(cc.init_concord(db), 1) == [{"op": "complete", "sid": "A", "text": "ev"}]


# ── the board mirror (2026-10-26): every pool transition of a task with a done check
#    repeats on the verified-tasks routes (agent-orchestrator #255/#259); the local outcome
#    never depends on them. ───────────────────────────────────────────────────────────

KEY = f"{cc.TASKS_REPO}#-7"
HUMAN = {"kind": "human", "approver": "J"}
_REAL_SPAWN = cc._spawn_board_sync


@pytest.fixture(autouse=True)
def _no_detached_sync(monkeypatch):
    """No test ever starts a real board-sync process. Returns the syncs it would start."""
    started = []
    monkeypatch.setattr(cc, "_spawn_board_sync", lambda sid, seat: started.append((sid, seat)))
    return started


class _Board:
    """Scripted stand-in for _tasks_post: records each call, answers by path. `renewed` is
    the keys a keyless renew returns; `codes[path]` overrides the status for a path."""

    def __init__(self, renewed=(), **codes):
        self.calls, self.codes, self.renewed, self.errs = [], codes, list(renewed), {}

    def __call__(self, path, body, timeout=None):
        self.calls.append((path, body))
        code = self.codes.get(path, 200)
        if code >= 400 and path in self.errs:
            return code, {"error_code": self.errs[path]}
        if path == "/tasks/upsert" and code in (200, 201):
            return 201, {"created": True, "task": {"repo": body["repo"], "issue_number": -7,
                                                   "title": body["title"], "status": "open"}}
        if path == "/tasks/lease" and "key" not in body:
            tasks = [{"repo": k.split("#")[0], "issue_number": int(k.split("#")[1])}
                     for k in self.renewed]
            return code, {"tasks": tasks, "count": len(tasks)}
        return code, {}

    def paths(self):
        return [p for p, _ in self.calls]


def _published(tmp_path, monkeypatch, accept=HUMAN, **codes):
    tmp_path.mkdir(parents=True, exist_ok=True)
    db, conn = _pool(tmp_path, "soak readout")
    board = _Board(**codes)
    monkeypatch.setattr(cc, "_tasks_post", board)
    monkeypatch.setattr(cc, "_seat", lambda: "claudeus")
    monkeypatch.setattr(cc, "BOARD_SYNC_EVERY_SEC", 0)  # every heartbeat syncs
    monkeypatch.setattr(cc, "RELEASE_GRACE_SEC", 0)
    # the detached sync, run in-process on the heartbeat's own connection
    monkeypatch.setattr(cc, "_spawn_board_sync",
                        lambda sid, seat: cc._board_sync(conn, sid, seat=seat))
    key, why = cc._task_publish(conn, 1, accept)
    board.calls.clear()
    return conn, board, key


def _pending(conn, tid):
    return [{"op": r[0], "sid": r[1], "text": r[2]} for r in conn.execute(
        "SELECT op, sid, text FROM pool_pending WHERE tid=? ORDER BY id", (tid,))]


RENEW_A = ("/tasks/lease", {"session_id": "A", "ttl_seconds": cc.DEFAULT_TTL_SEC})


def _holder_board(leases, calls):
    """A stand-in board that keeps leases holder-only, as the server does."""
    def board(path, body, timeout=None):
        sid, key = body["session_id"], body.get("key")
        calls.append((path, sid))
        if path == "/tasks/lease" and key is None:
            return 200, {"tasks": [{"repo": k.split("#")[0], "issue_number": int(k.split("#")[1])}
                                   for k, h in leases.items() if h == sid]}
        if leases.get(key) not in (None, sid):
            return (409, {"error_code": "lease_held"}) if path == "/tasks/lease" else (403, {})
        if path == "/tasks/lease":
            leases[key] = sid
        else:
            leases.pop(key, None)
        return 200, {}
    return board


def _lease(sid, seat="claudeus", key=KEY):
    body = {"key": key, "session_id": sid, "ttl_seconds": cc.DEFAULT_TTL_SEC}
    if seat:
        body["seat"] = seat
    return ("/tasks/lease", body)


def test_tasks_post_never_raises_and_never_follows_a_redirect(monkeypatch):
    import http.server
    import threading

    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append((self.path, self.headers.get("X-API-Key")))
            self.rfile.read(int(self.headers["Content-Length"]))
            if self.path == "/stall":  # a 500 whose body never arrives
                self.send_response(500)
                self.send_header("Content-Length", "100")
                self.end_headers()
                self.wfile.flush()
                time.sleep(2)
                return
            code, ctype, body, extra = {
                "/plain": (401, "text/plain", b"bus credential required\n", {}),
                "/json": (409, "application/json", b'{"error_code":"lease_held"}', {}),
                "/ok": (201, "application/json", b'{"created":true}', {}),
                "/list": (200, "application/json", b"[1, 2]", {}),
                "/moved": (302, "text/plain", b"", {"Location": "/elsewhere"}),
            }[self.path]
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_port}"
    hdrs = {"Content-Type": "application/json", "X-API-Key": "k"}
    monkeypatch.setattr(cc, "_bus_cfg", lambda: (base, hdrs))
    try:
        assert cc._tasks_post("/plain", {}) == (401, {})
        assert cc._tasks_post("/json", {}) == (409, {"error_code": "lease_held"})
        assert cc._tasks_post("/ok", {}) == (201, {"created": True})
        assert cc._tasks_post("/list", {}) == (200, {})  # JSON, but not an object
        assert cc._tasks_post("/stall", {}, timeout=0.5) == (500, {})
        assert cc._tasks_post("/moved", {}) == (302, {})
        assert [p for p, _ in hits].count("/elsewhere") == 0  # the key never followed it
    finally:
        srv.shutdown()
        srv.server_close()
    assert cc._tasks_post("/ok", {}, timeout=1) == (0, {})  # the server is gone: unreachable
    monkeypatch.setattr(cc, "_bus_cfg", lambda: (base, {"Content-Type": "application/json"}))
    n = len(hits)
    assert cc._tasks_post("/ok", {}) == (0, {}) and len(hits) == n  # no credential: no call
    monkeypatch.setattr(cc, "_bus_cfg", lambda: ("", {}))
    assert cc._tasks_post("/ok", {}) == (0, {})  # unconfigured


def test_only_a_task_with_a_done_check_reaches_the_board(tmp_path, monkeypatch, capsys):
    board = _Board()
    monkeypatch.setattr(cc, "_tasks_post", board)
    monkeypatch.setattr(cc, "_seat", lambda: "claudeus")
    monkeypatch.setattr(cc, "_bus_enabled", lambda ns: True)  # as for the real DB
    monkeypatch.setenv("GAIUS_CONCORD_DB", str(tmp_path / "c.db"))
    monkeypatch.delenv("GROK_AGENT", raising=False)
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "A")
    cc.cmd_concord(["task", "add", "no check"])
    assert "local only" in capsys.readouterr().out
    for argv in (["task", "take", "1"], ["task", "renew"]):
        try:
            cc.cmd_concord(argv)
        except SystemExit as e:
            assert e.code in (0, None)
    assert board.calls == []  # held, but never published: the heartbeat makes no call
    cc.cmd_concord(["task", "add", "checked", "--accept-pr", "example/widget#3"])
    assert board.paths() == ["/tasks/upsert"]
    assert board.calls[0][1]["acceptance"] == {"kind": "pr_merged", "repo": "example/widget",
                                               "pr": 3}
    with pytest.raises(SystemExit):  # accept on the local task publishes that same row
        cc.cmd_concord(["task", "accept", "1", "--accept-human", "J"])
    assert board.calls[1][1]["external_key"].split(":")[2] == "1"


def test_external_key_is_the_rows_own_and_accept_revises_the_same_row(tmp_path, monkeypatch):
    import sqlite3
    conn, board, key = _published(tmp_path / "a", monkeypatch)
    assert key == KEY and cc._remote_key(conn, 1) == KEY
    first = cc._external_key(conn, 1)
    assert first.startswith("concord:") and first.split(":")[2] == "1"
    assert cc._external_key(conn, 1) == first  # minted once
    # a copy of this DB (or a restored backup) reuses pool ids for new tasks: never keys
    conn.execute("INSERT INTO pool_tasks (title, status, created_at) VALUES ('two', 'open', ?)",
                 (cc._utcnow(),))
    conn.commit()
    with sqlite3.connect(str(tmp_path / "copy.db")) as dst:
        conn.backup(dst)
    copy = cc.init_concord(str(tmp_path / "copy.db"))
    assert cc._external_key(copy, 1) == first  # the same task in both copies
    assert cc._external_key(copy, 2) != cc._external_key(conn, 2)
    # publishing again (task accept) upserts the same external key: one board row
    board.calls.clear()
    assert cc._task_publish(conn, 1, {"kind": "http", "url": "https://x/ok"})[0] == KEY
    assert board.calls[0][1]["external_key"] == first


def test_the_key_is_stored_before_the_upsert_so_a_lost_answer_retries_the_same_row(
        tmp_path, monkeypatch):
    _, conn = _pool(tmp_path, "soak readout")
    sent = []

    def upsert(code, created):
        def post(path, body, timeout=None):
            sent.append(body["external_key"])
            return code, {"created": created, "task": {"repo": cc.TASKS_REPO,
                                                       "issue_number": -9}}
        return post
    monkeypatch.setattr(cc, "_tasks_post", upsert(0, True))  # created, answer lost
    assert cc._task_publish(conn, 1, HUMAN)[0] == ""
    monkeypatch.setattr(cc, "_tasks_post", upsert(200, False))
    assert cc._task_publish(conn, 1, HUMAN)[0] == f"{cc.TASKS_REPO}#-9"
    assert sent[0] == sent[1] == cc._external_key(conn, 1)
    # a row published by a build that never stored its key is not upserted again: that
    # would mint a second board row for it
    conn.execute("UPDATE pool_tasks SET external_key='' WHERE id=1")
    conn.commit()
    key, why = cc._task_publish(conn, 1, HUMAN)
    assert key == "" and "did not keep" in why and len(sent) == 2


def test_take_and_release_mirror_by_key_with_the_seat(tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch)
    assert cc._task_take(conn, 1, "A", 0, "a", remote=True) is True
    assert cc._task_release(conn, 1, "handing to grokus", "A", remote=True) is True
    assert board.calls == [_lease("A"), ("/tasks/lease/release", {
        "key": KEY, "session_id": "A", "reason": "handing to grokus"})]
    assert _pending(conn, 1) == []
    # a shell session has no heartbeat to renew a board lease: its take stays local
    board.calls.clear()
    assert cc._task_take(conn, 1, "shell-42", 42, "sh", remote=True) is True
    cc._task_renew(conn, "shell-42", remote=True)  # nor does its renew lease it
    assert board.calls == []
    cc._queue_pending(conn, 1, "release", "old", "x")
    conn.commit()
    cc._task_renew(conn, "shell-42", remote=True)  # it still sends what is queued
    assert board.paths() == ["/tasks/lease/release"]


def test_heartbeat_renews_in_one_keyless_call_and_releases_only_what_it_lost(tmp_path,
                                                                            monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch)
    cc._task_take(conn, 1, "A", 0, "a", remote=True)
    board.calls.clear()
    board.renewed = [KEY]
    assert cc._task_renew(conn, "A", remote=True) == 1
    assert board.calls == [("/tasks/lease", {"session_id": "A",
                                             "ttl_seconds": cc.DEFAULT_TTL_SEC})]
    board.calls.clear()
    board.renewed = []  # the server expired it: retake by key
    cc._task_renew(conn, "A", remote=True)
    assert board.calls[1:] == [_lease("A")]
    # a session that holds nothing makes no call
    board.calls.clear()
    assert cc._task_renew(conn, "B", remote=True) == 0
    assert board.calls == []


def test_the_heartbeat_never_waits_on_the_board_and_starts_one_sync_a_minute(
        tmp_path, monkeypatch):
    import sqlite3
    conn, board, _ = _published(tmp_path, monkeypatch)
    started = []
    monkeypatch.setattr(cc, "_spawn_board_sync", lambda sid, seat: started.append((sid, seat)))
    monkeypatch.setattr(cc, "BOARD_SYNC_EVERY_SEC", 60)
    assert cc._task_renew(conn, "A", remote=True) == 0 and started == []  # no work: none
    for t in ("two", "three"):
        conn.execute("INSERT INTO pool_tasks (title, status, created_at, remote_key) "
                     "VALUES (?,'open',?,?)", (t, cc._utcnow(), f"{cc.TASKS_REPO}#{t}"))
    conn.commit()
    for tid in (1, 2, 3):
        cc._task_take(conn, tid, "A", 0, "a")

    def hung(path, body, timeout=None):
        time.sleep(5)
        return 0, {}
    monkeypatch.setattr(cc, "_tasks_post", hung)
    t0 = time.monotonic()
    for _ in range(3):
        assert cc._task_renew(conn, "A", remote=True) == 3
    assert time.monotonic() - t0 < 0.5
    assert started == [("A", "claudeus")]  # once a minute, with the seat it found
    cc._queue_pending(conn, 2, "release", "Z", "x")  # queued since: the next one starts now
    conn.commit()
    cc._task_renew(conn, "A", remote=True)
    cc._task_renew(conn, "A", remote=True)
    assert len(started) == 2
    # another hook wins the mark between this one's read and its write: it starts nothing
    cc._queue_pending(conn, 2, "release", "Z", "y")
    conn.commit()
    real = cc._held_keys

    def racing(c, sid):
        with sqlite3.connect(str(tmp_path / "c.db")) as other:
            other.execute("UPDATE board_syncs SET at=? WHERE sid='A'", (cc._utcnow(),))
        return real(c, sid)
    monkeypatch.setattr(cc, "_held_keys", racing)
    monkeypatch.setattr(cc, "_tasks_post", board)
    conn.execute("DELETE FROM pool_pending")  # held keys alone make it read them
    conn.execute("UPDATE board_syncs SET at='2000-01-01T00:00:00.000000Z'")
    conn.commit()
    assert cc._board_sync_start(conn, "A") is False and len(started) == 2


def test_the_sync_starts_detached_with_its_seat_and_outside_the_project_tree(
        tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    monkeypatch.setattr(cc, "CONCORD_DB", tmp_path / "concord.db")
    # the child's own entry point parses the command it is given
    env = dict(os.environ, PYTHONPATH=os.path.dirname(os.path.dirname(cc.__file__)))
    out = subprocess.run([sys.executable, "-c", cc._CLI_CODE, "task", "board-sync", "--help"],
                         env=env, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0 and "--seat" in out.stdout
    seen = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: seen.append((argv, kw)))
    _REAL_SPAWN("A", "grokus")
    argv, kw = seen[0]
    assert argv[:3] == [sys.executable, "-c", cc._CLI_CODE] and argv[3:] == [
        "task", "board-sync", "--session", "A", "--seat", "grokus"]
    assert kw["start_new_session"] is True and kw["cwd"] == str(tmp_path)
    assert {kw[k] for k in ("stdin", "stdout")} == {subprocess.DEVNULL}
    assert kw["stderr"].name == str(tmp_path / "logs" / "concord-board-sync.log")


def test_a_log_that_will_not_open_still_starts_the_sync(tmp_path, monkeypatch):
    import subprocess
    monkeypatch.setattr(cc, "CONCORD_DB", tmp_path / "concord.db")
    (tmp_path / "logs").write_text("")  # a file where the log directory goes
    seen = []
    monkeypatch.setattr(subprocess, "Popen", lambda argv, **kw: seen.append(kw))
    _REAL_SPAWN("A", "grokus")
    assert len(seen) == 1 and seen[0]["stderr"] is subprocess.DEVNULL


def test_board_sync_runs_under_the_alarm_one_at_a_time_with_the_seat_it_was_given(
        tmp_path, monkeypatch):
    import fcntl
    import signal
    import threading
    conn, board, _ = _published(tmp_path, monkeypatch)
    cc._task_take(conn, 1, "A", 0, "a")
    conn.close()
    alarms, armed = [], []
    monkeypatch.setattr(signal, "alarm", alarms.append)
    monkeypatch.setattr(signal, "signal", lambda *a: armed.append(a))
    monkeypatch.setattr(signal, "pthread_sigmask", lambda *a: armed.append(a))
    monkeypatch.setattr(cc, "_bus_enabled", lambda ns: True)  # as for the real DB
    monkeypatch.setenv("GAIUS_CONCORD_DB", str(tmp_path / "c.db"))
    monkeypatch.setattr(cc, "_seat", lambda: "")  # a reparented child finds no harness
    run = threading.Thread(target=cc.cmd_concord, args=(
        ["task", "board-sync", "--session", "A", "--seat", "grokus"],))
    with open(str(tmp_path / "c.db") + ".board-lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # another sync is running
        run.start()
        run.join(0.5)
        assert run.is_alive() and board.calls == []
    run.join(5)
    assert not run.is_alive()
    assert alarms == [cc.BOARD_SYNC_BUDGET_SEC] * 2  # waiting, then working
    # an ignored or blocked SIGALRM inherited from the parent would void that bound
    assert armed == [(signal.SIGALRM, signal.SIG_DFL), (signal.SIG_UNBLOCK, [signal.SIGALRM])]
    assert board.calls == [RENEW_A, _lease("A", seat="grokus")]


def test_a_sync_killed_mid_run_keeps_every_answer_it_already_had(tmp_path, monkeypatch):
    import sqlite3
    conn, board, _ = _published(tmp_path, monkeypatch)
    two = _second(conn, "done")
    cc._queue_pending(conn, 1, "release", "Z", "a")
    cc._queue_pending(conn, two, "release", "Z", "b")
    conn.commit()

    def killed(path, body, timeout=None):  # the budget's alarm, as far as this run can tell
        if body.get("key") == KEY2:
            raise SystemExit
        return board(path, body, timeout)
    monkeypatch.setattr(cc, "_tasks_post", killed)
    with pytest.raises(SystemExit):
        cc._board_sync(conn, "C")
    with sqlite3.connect(str(tmp_path / "c.db")) as other:
        assert other.execute("SELECT tid FROM pool_pending").fetchall() == [(two,)]


def test_unanswered_done_is_queued_and_any_heartbeat_completes_it(tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch, **{"/tasks/lease/complete": 0})
    cc._task_take(conn, 1, "A", 0, "a", remote=True)
    assert cc._task_close(conn, 1, "done", "A", "gate on 17 nodes", remote=True) is True
    assert _status(conn, 1) == "done"
    assert _pending(conn, 1) == [{"op": "complete", "sid": "A", "text": "gate on 17 nodes"}]
    # still unreachable: the heartbeat of a session that holds nothing retries, keeps it
    board.calls.clear()
    cc._task_renew(conn, "B", remote=True)
    assert board.paths() == ["/tasks/lease", "/tasks/lease/complete"]
    assert _pending(conn, 1) != []
    # the board answers: completed as the session that closed it, then forgotten
    board.codes.clear()
    board.calls.clear()
    cc._task_renew(conn, "B", remote=True)
    assert board.calls == [_lease("A"), ("/tasks/lease/complete", {
        "key": KEY, "session_id": "A", "evidence": "gate on 17 nodes"})]
    assert _pending(conn, 1) == []
    board.calls.clear()
    cc._task_renew(conn, "B", remote=True)
    assert board.calls == []


def test_refused_done_only_releases(tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch, **{"/tasks/lease/complete": 404})
    assert cc._task_close(conn, 1, "done", "A", remote=True) is True
    assert board.paths() == ["/tasks/lease", "/tasks/lease/complete", "/tasks/lease/release"]
    assert "refused completion (HTTP 404)" in board.calls[2][1]["reason"]
    assert _pending(conn, 1) == []  # a refusal is final: nothing to retry


DROP = ("/tasks/lease/cancel", {"key": KEY, "session_id": "A",
                                "reason": "dropped from the concord pool"})


@pytest.mark.parametrize("taken", [True, False])
def test_drop_leases_then_cancels_and_never_calls_the_ungated_route(
        tmp_path, monkeypatch, taken):
    conn, board, _ = _published(tmp_path, monkeypatch)
    if taken:
        cc._task_take(conn, 1, "A", 0, "a", remote=True)
        board.calls.clear()
    # holder-only: an untaken task has no holder, so drop takes the lease before cancelling
    assert cc._task_close(conn, 1, "dropped", "A", remote=True) is True
    assert board.calls == [_lease("A"), DROP]
    assert _status(conn, 1) == "dropped" and _pending(conn, 1) == []


@pytest.mark.parametrize("codes, paths", [
    ({"/tasks/lease/cancel": 404}, ["/tasks/lease", "/tasks/lease/cancel", "/tasks/lease/release"]),
    ({"/tasks/lease/cancel": 409}, ["/tasks/lease", "/tasks/lease/cancel"]),
    ({"/tasks/lease/cancel": 403}, ["/tasks/lease", "/tasks/lease/cancel"]),
    ({"/tasks/lease": 409}, ["/tasks/lease"]),
])
def test_drop_falls_back_to_release_until_the_route_ships_and_a_refusal_is_final(
        tmp_path, monkeypatch, codes, paths):
    conn, board, _ = _published(tmp_path, monkeypatch, **codes)
    assert cc._task_close(conn, 1, "dropped", "A", remote=True) is True
    assert board.paths() == paths
    assert _pending(conn, 1) == []


def test_unanswered_drop_is_queued_and_the_heartbeat_cancels_it(tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch, **{"/tasks/lease/cancel": 503})
    assert cc._task_close(conn, 1, "dropped", "A", remote=True) is True
    assert _pending(conn, 1) == [{"op": "cancel", "sid": "A",
                                  "text": "dropped from the concord pool"}]
    board.codes.clear()
    board.calls.clear()
    cc._task_renew(conn, "B", remote=True)
    assert board.calls == [_lease("A"), DROP]
    assert _pending(conn, 1) == []
    # queued while the route was missing: the retry releases instead, and that is final too
    conn, board, _ = _published(tmp_path / "c", monkeypatch, **{"/tasks/lease": 0})
    cc._task_close(conn, 1, "dropped", "A", remote=True)
    board.codes = {"/tasks/lease/cancel": 404}
    board.calls.clear()
    cc._task_renew(conn, "B", remote=True)
    assert board.paths() == ["/tasks/lease", "/tasks/lease/cancel", "/tasks/lease/release"]
    assert _pending(conn, 1) == []


KEY2 = f"{cc.TASKS_REPO}#-8"


def _second(conn, status="open", key=KEY2):
    conn.execute("INSERT INTO pool_tasks (title, status, created_at, remote_key, external_key) "
                 "VALUES ('two', ?, ?, ?, 'concord:h:2:x')", (status, cc._utcnow(), key))
    conn.commit()
    return 2


def test_two_unanswered_calls_for_one_task_both_survive_and_go_oldest_first(
        tmp_path, monkeypatch):
    # the reaper queues the dead taker's release with the bus down, the next taker finishes
    # the task, and its completion must not overwrite that release
    conn, board, _ = _published(tmp_path, monkeypatch)
    cc._task_take(conn, 1, "dead", 0, "d", remote=True)
    conn.execute("UPDATE pool_tasks SET lease_until='2000-01-01T00:00:00Z' WHERE id=1")
    conn.commit()
    board.codes = {"/tasks/lease": 0, "/tasks/lease/release": 0}
    assert cc._reap_pool(conn) == 1
    assert cc._task_take(conn, 1, "B", 0, "b", remote=True) is True
    assert cc._task_close(conn, 1, "done", "B", "shipped", remote=True) is True
    assert [(p["op"], p["sid"]) for p in _pending(conn, 1)] == [("release", "dead"),
                                                                ("complete", "B")]
    board.codes.clear()
    board.calls.clear()
    cc._task_renew(conn, "C", remote=True)
    assert [(p, b["session_id"]) for p, b in board.calls] == [
        ("/tasks/lease/release", "dead"), ("/tasks/lease", "B"), ("/tasks/lease/complete", "B")]
    assert board.calls[1] == _lease("B")  # the closer's seat, kept with the queued call
    assert _pending(conn, 1) == []


def test_a_close_sends_the_tasks_queued_calls_before_its_own(tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch)
    cc._queue_pending(conn, 1, "release", "dead", "reclaimed")
    conn.commit()
    assert cc._task_close(conn, 1, "dropped", "A", remote=True) is True
    assert [(p, b["session_id"]) for p, b in board.calls] == [
        ("/tasks/lease/release", "dead"), ("/tasks/lease", "A"), ("/tasks/lease/cancel", "A")]
    assert _pending(conn, 1) == []


def test_a_lease_held_elsewhere_keeps_the_call_queued_without_stopping_the_run(
        tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch, **{"/tasks/lease": 409})
    board.errs = {"/tasks/lease": "lease_held"}
    assert cc._task_close(conn, 1, "done", "A", "ev", remote=True) is True
    assert board.paths() == ["/tasks/lease"]  # A never held it: nothing to release
    assert _pending(conn, 1) == [{"op": "complete", "sid": "A", "text": "ev"}]
    two = _second(conn, "done")
    cc._queue_pending(conn, two, "release", "A", "x")
    three = _keyed(conn, "done", f"{cc.TASKS_REPO}#-6")
    cc._queue_pending(conn, three, "complete", "A", "y")
    conn.commit()
    board.calls.clear()
    cc._task_renew(conn, "C", remote=True)  # releases first, then both completes
    assert board.paths() == ["/tasks/lease/release", "/tasks/lease", "/tasks/lease"]
    assert _pending(conn, 1) != [] and _pending(conn, two) == [] and _pending(conn, three) != []
    board.errs = {"/tasks/lease": "not_leasable"}  # terminal on the board: final
    cc._task_renew(conn, "C", remote=True)
    assert _pending(conn, 1) == [] and _pending(conn, three) == []


def test_a_task_dropped_here_while_another_session_leases_it_ends_cancelled(
        tmp_path, monkeypatch):
    conn, _, _ = _published(tmp_path, monkeypatch)
    _second(conn)
    cc._task_take(conn, 1, "B", 0, "b")
    cc._task_take(conn, 2, "B", 0, "b")
    leases, calls = {KEY: "B", KEY2: "B", "example/other#5": "B"}, []
    monkeypatch.setattr(cc, "_tasks_post", _holder_board(leases, calls))
    assert cc._task_close(conn, 1, "dropped", "A", remote=True) is True
    assert _pending(conn, 1)[0]["op"] == "cancel"
    # B's renew still returns the lease; B lets go of it (the task is closed here), and the
    # cancel queued behind that lands in the same run
    cc._task_renew(conn, "B", remote=True)
    assert calls[-4:] == [("/tasks/lease", "B"), ("/tasks/lease/release", "B"),
                          ("/tasks/lease", "A"), ("/tasks/lease/cancel", "A")]
    assert leases == {KEY2: "B", "example/other#5": "B"}  # never a lease outside the pool
    assert _pending(conn, 1) == []


def _keyed(conn, status, key):
    conn.execute("INSERT INTO pool_tasks (title, status, created_at, remote_key, external_key) "
                 "VALUES ('t', ?, ?, ?, 'concord:h:n:x')", (status, cc._utcnow(), key))
    conn.commit()
    return conn.execute("SELECT MAX(id) FROM pool_tasks").fetchone()[0]


def test_every_sync_renews_first_and_a_failing_queued_call_blocks_nothing(
        tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch)
    cc._task_take(conn, 1, "A", 0, "a")
    two = _second(conn, "done")
    three = _keyed(conn, "done", f"{cc.TASKS_REPO}#-6")
    cc._queue_pending(conn, two, "release", "Z", "x")
    cc._queue_pending(conn, three, "complete", "Z", "ev", "grokus")
    conn.commit()

    def failing(path, body, timeout=None):  # every call about task two fails, every time
        if body.get("key") == KEY2:
            board.calls.append((path, body))
            return 503, {}
        return board(path, body, timeout)
    monkeypatch.setattr(cc, "_tasks_post", failing)
    board.renewed = [KEY]
    cc._task_renew(conn, "A", remote=True)
    assert board.paths() == ["/tasks/lease", "/tasks/lease/release", "/tasks/lease",
                             "/tasks/lease/complete"]
    assert "key" not in board.calls[0][1]
    assert board.calls[2] == _lease("Z", seat="grokus", key=f"{cc.TASKS_REPO}#-6")
    assert _pending(conn, three) == [] and len(_pending(conn, two)) == 1
    for _ in range(2):  # still failing: the renew is never starved behind it
        board.calls.clear()
        cc._task_renew(conn, "A", remote=True)
        assert board.paths() == ["/tasks/lease", "/tasks/lease/release"]
        assert "key" not in board.calls[0][1]
    board.codes = {"/tasks/lease": 429}  # throttled: the run stops at the renew
    board.calls.clear()
    cc._task_renew(conn, "A", remote=True)
    assert board.paths() == ["/tasks/lease"]


def test_a_re_lease_that_always_fails_never_holds_up_the_queue(tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch)
    cc._task_take(conn, 1, "A", 0, "a")  # held here, terminal on the board by another route
    two = _second(conn, "done")
    cc._queue_pending(conn, two, "complete", "Z", "ev")
    conn.commit()

    def post(path, body, timeout=None):
        if body.get("key") == KEY:
            board.calls.append((path, body))
            return 409, {"error_code": "not_leasable"}
        return board(path, body, timeout)
    monkeypatch.setattr(cc, "_tasks_post", post)
    cc._task_renew(conn, "A", remote=True)
    assert board.calls == [RENEW_A, _lease("A"), _lease("Z", seat="", key=KEY2), (
        "/tasks/lease/complete", {"key": KEY2, "session_id": "Z", "evidence": "ev"})]
    assert _pending(conn, two) == []


def test_a_lost_board_lease_is_taken_back_by_the_next_sync(tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch)
    monkeypatch.setattr(cc, "BOARD_SYNC_EVERY_SEC", 60)
    # a take the board never saw: the next heartbeat syncs at once and leases it again
    board.codes = {"/tasks/lease": 0}
    cc._task_take(conn, 1, "A", 0, "a", remote=True)
    board.codes.clear()
    board.calls.clear()
    cc._task_renew(conn, "A", remote=True)
    assert board.calls == [RENEW_A, _lease("A")]
    # a take whose fresh lease a release still in flight freed: the same, inside the minute
    two = _second(conn)
    board.renewed = [KEY]
    cc._task_take(conn, two, "A", 0, "a", remote=True)
    board.calls.clear()
    cc._task_renew(conn, "A", remote=True)
    assert board.calls == [RENEW_A, _lease("A", key=KEY2)]
    board.calls.clear()  # nothing lost and nothing queued: the next one waits its minute
    cc._task_renew(conn, "A", remote=True)
    assert board.calls == []


def test_a_sync_lets_go_of_every_pool_lease_this_session_no_longer_holds(tmp_path,
                                                                        monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch)
    monkeypatch.setattr(cc, "RELEASE_GRACE_SEC", 60)
    two = _second(conn)
    cc._task_take(conn, two, "A", 0, "a")  # held here: kept
    _keyed(conn, "open", f"{cc.TASKS_REPO}#-6")  # released here, still leased there
    other = _keyed(conn, "open", f"{cc.TASKS_REPO}#-5")
    cc._task_take(conn, other, "Z", 0, "z")  # another session's now
    closed = _keyed(conn, "open", f"{cc.TASKS_REPO}#-4")
    cc._task_close(conn, closed, "done", "B")  # another session's close: its complete waits
    board.renewed = [KEY, KEY2, f"{cc.TASKS_REPO}#-6", f"{cc.TASKS_REPO}#-5",
                     f"{cc.TASKS_REPO}#-4", "example/other#5"]
    assert cc._task_close(conn, 1, "done", "A") is True  # this session's close, in flight
    cc._task_renew(conn, "A", remote=True)
    released = [b["key"] for p, b in board.calls if p == "/tasks/lease/release"]
    assert released == [f"{cc.TASKS_REPO}#-4", f"{cc.TASKS_REPO}#-5",
                        f"{cc.TASKS_REPO}#-6"]  # never one outside the pool
    conn.execute("UPDATE pool_tasks SET done_at='2000-01-01T00:00:00.000000Z' WHERE id=1")
    conn.commit()
    board.calls.clear()
    cc._task_renew(conn, "A", remote=True)
    assert ("/tasks/lease/release", {"key": KEY, "session_id": "A", "reason":
            "not held by this session in the concord pool"}) in board.calls


def test_a_take_that_commits_while_the_renew_is_out_keeps_its_lease(tmp_path, monkeypatch):
    import sqlite3
    conn, board, _ = _published(tmp_path, monkeypatch)
    cc._task_take(conn, _second(conn), "A", 0, "a")  # A holds a task, so its sync renews

    def racing(path, body, timeout=None):
        if path == "/tasks/lease" and "key" not in body:  # A's take of #1 lands meanwhile
            with sqlite3.connect(str(tmp_path / "c.db")) as other:
                cc._task_take(other, 1, "A", 0, "a")
            board.renewed = [KEY, KEY2]
        return board(path, body, timeout)
    monkeypatch.setattr(cc, "_tasks_post", racing)
    cc._task_renew(conn, "A", remote=True)
    assert board.paths() == ["/tasks/lease"]


def test_take_close_and_release_call_the_board_under_the_sync_lock(tmp_path, monkeypatch):
    import fcntl
    conn, board, _ = _published(tmp_path, monkeypatch)
    path = str(tmp_path / "c.db") + ".board-lock"
    locked = []

    def probing(p, body, timeout=None):  # could a sync start now?
        with open(path, "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked.append(False)
            except BlockingIOError:
                locked.append(True)
        return board(p, body, timeout)
    monkeypatch.setattr(cc, "_tasks_post", probing)
    cc._task_take(conn, 1, "A", 0, "a", remote=True)
    cc._task_release(conn, 1, "x", "A", remote=True)
    cc._task_close(conn, 1, "done", "A", "ev", remote=True)
    assert len(locked) == 4 and all(locked)  # lease, release, lease, complete
    # a sync stuck holding it never stalls a command past the wait
    monkeypatch.setattr(cc, "BOARD_LOCK_WAIT_SEC", 0.2)
    two = _second(conn)
    with open(path, "a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        t0 = time.monotonic()
        assert cc._task_take(conn, two, "A", 0, "a", remote=True) is True
        assert 0.2 <= time.monotonic() - t0 < 1.0


def test_a_queued_release_goes_before_an_older_complete_it_unblocks(tmp_path, monkeypatch):
    conn, _, _ = _published(tmp_path, monkeypatch)
    leases, calls = {KEY: "dead"}, []
    monkeypatch.setattr(cc, "_tasks_post", _holder_board(leases, calls))
    cc._queue_pending(conn, 1, "complete", "B", "ev")
    cc._queue_pending(conn, 1, "release", "dead", "reclaimed")
    conn.commit()
    cc._task_renew(conn, "C", remote=True)
    assert calls == [("/tasks/lease/release", "dead"), ("/tasks/lease", "B"),
                     ("/tasks/lease/complete", "B")]
    assert _pending(conn, 1) == []


def test_a_close_that_loses_its_own_fresh_lease_is_queued_not_dropped(tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch, **{"/tasks/lease/complete": 403,
                                                           "/tasks/lease/cancel": 403,
                                                           "/tasks/lease/release": 403})
    board.errs = {p: "not_holder" for p in board.codes}
    assert cc._task_close(conn, 1, "done", "A", "ev", remote=True) is True
    assert board.paths() == ["/tasks/lease", "/tasks/lease/complete"]  # no release
    assert _pending(conn, 1) == [{"op": "complete", "sid": "A", "text": "ev"}]
    two = _second(conn)
    cc._task_close(conn, two, "dropped", "A", remote=True)
    assert [p["op"] for p in _pending(conn, two)] == ["cancel"]
    # a queued release that is not_holder is final: that lease is simply gone
    three = _keyed(conn, "open", f"{cc.TASKS_REPO}#-6")
    cc._queue_pending(conn, three, "release", "A", "x")
    conn.commit()
    cc._task_renew(conn, "C", remote=True)
    assert _pending(conn, three) == [] and len(_pending(conn, 1)) == 1


def test_a_take_drops_only_the_releases_queued_before_its_lease(tmp_path, monkeypatch):
    import sqlite3
    conn, board, _ = _published(tmp_path, monkeypatch, **{"/tasks/lease/release": 0})
    cc._queue_pending(conn, 1, "release", "old", "stale")
    conn.commit()

    def racing(path, body, timeout=None):  # this session releases while the lease is out
        if path == "/tasks/lease" and body.get("key"):
            with sqlite3.connect(str(tmp_path / "c.db")) as other:
                cc._queue_pending(other, 1, "release", "A", "after the lease")
        return board(path, body, timeout)
    monkeypatch.setattr(cc, "_tasks_post", racing)
    assert cc._task_take(conn, 1, "A", 0, "a", remote=True) is True
    assert _pending(conn, 1) == [{"op": "release", "sid": "A", "text": "after the lease"}]


def test_a_call_queued_during_the_heartbeat_survives_it(tmp_path, monkeypatch):
    import sqlite3
    conn, board, _ = _published(tmp_path, monkeypatch)
    cc._queue_pending(conn, 1, "release", "A", "first")
    conn.commit()

    def racing(path, body, timeout=None):  # another process queues while this call waits
        with sqlite3.connect(str(tmp_path / "c.db")) as other:
            cc._queue_pending(other, 1, "release", "B", "second")
        return board(path, body, timeout)
    monkeypatch.setattr(cc, "_tasks_post", racing)
    cc._task_renew(conn, "C", remote=True)
    assert _pending(conn, 1) == [{"op": "release", "sid": "B", "text": "second"}]


def test_a_take_that_wins_the_lease_drops_a_stale_queued_release(tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch, **{"/tasks/lease/release": 0})
    cc._task_take(conn, 1, "A", 0, "a", remote=True)
    cc._task_release(conn, 1, "back in a minute", "A", remote=True)
    assert [p["op"] for p in _pending(conn, 1)] == ["release"]
    # the take's flush gets no answer but its lease does: the old release must not free it
    assert cc._task_take(conn, 1, "A", 0, "a", remote=True) is True
    assert _pending(conn, 1) == []
    board.codes.clear()
    board.calls.clear()
    board.renewed = [KEY]
    cc._task_renew(conn, "A", remote=True)
    assert "/tasks/lease/release" not in board.paths()


def test_an_upgraded_db_opens_without_a_write_and_racing_inits_move_a_slot_once(
        tmp_path, monkeypatch):
    import sqlite3
    import threading
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    with sqlite3.connect(db) as c:  # a DB that ran the single-slot build
        c.execute("ALTER TABLE pool_tasks ADD COLUMN remote_pending TEXT DEFAULT ''")
    writer = sqlite3.connect(db)
    writer.execute("BEGIN IMMEDIATE")  # another process mid-write
    opened = threading.Thread(target=lambda: cc.init_concord(db).close())
    opened.start()
    opened.join(1)
    alive = opened.is_alive()
    writer.rollback()
    opened.join(20)
    assert not alive  # nothing to move: no write lock to wait for
    with sqlite3.connect(db) as c:
        c.execute("INSERT INTO pool_tasks (title, status, created_at, remote_pending) VALUES "
                  "('t', 'done', '', '{\"op\": \"complete\", \"sid\": \"A\"}')")
    slot = sqlite3.connect(db).execute(
        "SELECT id, remote_pending FROM pool_tasks WHERE remote_pending != ''").fetchone()
    cc.init_concord(db).close()

    class Stale(sqlite3.Connection):  # another init read the slot before this one moved it
        def execute(self, sql, *a):
            if sql.startswith("SELECT id, remote_pending"):
                return super().execute("SELECT ?, ?", slot)
            return super().execute(sql, *a)
    real = sqlite3.connect
    monkeypatch.setattr(cc.sqlite3, "connect", lambda p, *a, **k: real(p, *a, factory=Stale, **k))
    conn = cc.init_concord(db)
    assert [p["op"] for p in _pending(conn, slot[0])] == ["complete"]


def test_a_concurrent_first_init_that_loses_the_race_still_opens(tmp_path, monkeypatch):
    import sqlite3
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()  # the winner has added every column

    class Stale(sqlite3.Connection):  # the loser read the columns before those ALTERs
        def execute(self, sql, *a):
            if sql.startswith("PRAGMA table_info"):
                return super().execute("SELECT 0, 'x' WHERE 0")
            return super().execute(sql, *a)
    real = sqlite3.connect
    monkeypatch.setattr(cc.sqlite3, "connect", lambda p, *a, **k: real(p, *a, factory=Stale, **k))
    cc.init_concord(db).close()


def test_a_call_queued_past_one_ttl_is_given_up_and_published(tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch)
    cc._queue_pending(conn, 1, "complete", "gone-session", "ev")
    conn.execute("UPDATE pool_pending SET queued_at='2000-01-01T00:00:00.000000Z'")
    conn.commit()
    cc._task_renew(conn, "C", remote=True)
    assert board.calls == [] and _pending(conn, 1) == []
    assert any("given up" in f and "complete #1" in f
               for f in _findings_by(conn, cc.TASK_REAPER_SID))


def test_reaped_taker_lease_is_released_before_the_next_take(tmp_path, monkeypatch):
    conn, board, _ = _published(tmp_path, monkeypatch)
    cc._task_take(conn, 1, "dead", 0, "d", remote=True)
    conn.execute("UPDATE pool_tasks SET lease_until='2000-01-01T00:00:00Z' WHERE id=1")
    conn.commit()
    assert cc._reap_pool(conn) == 1
    assert [p["sid"] for p in _pending(conn, 1)] == ["dead"]
    board.calls.clear()
    assert cc._task_take(conn, 1, "B", 0, "b", remote=True) is True
    assert board.paths() == ["/tasks/lease/release", "/tasks/lease"]
    assert board.calls[0][1]["session_id"] == "dead" and board.calls[1] == _lease("B")
    assert _pending(conn, 1) == []


def test_end_session_commits_its_finding_first_and_queues_an_unanswered_release(
        tmp_path, monkeypatch):
    import sqlite3
    conn, board, _ = _published(tmp_path, monkeypatch)
    cc._task_take(conn, 1, "A", 0, "a", remote=True)
    board.calls.clear()
    on_disk = []

    def watching(path, body, timeout=None):  # what a kill during this call would leave
        with sqlite3.connect(str(tmp_path / "c.db")) as other:
            on_disk.append(other.execute(
                "SELECT COUNT(*) FROM findings WHERE session_id='A'").fetchone()[0])
        return board(path, body, timeout)
    monkeypatch.setattr(cc, "_tasks_post", watching)
    released = cc._task_end_session(conn, "A", "session ended without closing it", remote=True)
    assert [t["id"] for t in released] == [1]
    assert on_disk == [1]
    assert board.calls == [("/tasks/lease/release", {
        "session_id": "A", "reason": "session ended without closing it"})]
    assert _pending(conn, 1) == []
    # a hung board: the hook returns inside its budget, the finding is on disk, and the
    # release waits in the queue for the next heartbeat
    cc._task_take(conn, 1, "A", 0, "a")
    conn.execute("UPDATE pool_tasks SET remote_key=? WHERE id=1", (KEY,))
    conn.commit()

    def hung(path, body, timeout=None):
        time.sleep(5)
        return 0, {}
    monkeypatch.setattr(cc, "_tasks_post", hung)
    t0 = time.monotonic()
    cc._task_end_session(conn, "A", "gone", remote=True)
    assert time.monotonic() - t0 < cc.TASKS_TIMEOUT_SEC + 0.5
    assert len(_findings_by(conn, "A")) == 2
    assert _pending(conn, 1) == [{"op": "release", "sid": "A", "text": "gone"}]


def test_bus_is_off_for_any_db_but_the_default(tmp_path, monkeypatch):
    ns = argparse.Namespace(db="")
    monkeypatch.delenv("GAIUS_CONCORD_DB", raising=False)
    assert cc._bus_enabled(ns) is True
    monkeypatch.setenv("GAIUS_CONCORD_DB", str(cc.CONCORD_DB))
    assert cc._bus_enabled(ns) is True
    monkeypatch.setenv("GAIUS_CONCORD_DB", str(tmp_path / "scratch.db"))
    assert cc._bus_enabled(ns) is False
    assert cc._bus_enabled(argparse.Namespace(db=str(tmp_path / "x.db"))) is False


def test_scratch_db_cli_never_reaches_the_board(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("a --db run reached the board")
    monkeypatch.setattr(cc, "_tasks_post", boom)
    monkeypatch.delenv("GROK_AGENT", raising=False)
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "A")
    db = str(tmp_path / "c.db")
    for argv in (["task", "add", "t", "--accept-human", "J"], ["task", "take", "1"],
                 ["task", "accept", "1", "--accept-human", "J"], ["task", "renew"],
                 ["task", "done", "1", "--evidence", "e"]):
        try:
            cc.cmd_concord(["--db", db] + argv)
        except SystemExit as e:
            assert e.code in (0, None)
    monkeypatch.setenv("GAIUS_CONCORD_DB", db)  # the same sandbox, chosen by environment
    for argv in (["task", "add", "u", "--accept-human", "J"], ["task", "take", "2"],
                 ["task", "renew"], ["task", "done", "2"]):
        try:
            cc.cmd_concord(argv)
        except SystemExit as e:
            assert e.code in (0, None)


# ── prompt-delta cursor: deliver-once, own-exclusion, steal surfacing ────────────────

def _brief(db, scope, session, capsys):
    import argparse
    cc._concord_brief(argparse.Namespace(db=db, scope=scope, session=session))
    return capsys.readouterr().out


def test_prompt_delta_delivers_once(tmp_path, capsys):
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    assert _brief(db, "prompt", "viewer", capsys) == ""  # first call: init cursor silently
    conn = cc.init_concord(db)
    conn.execute(
        "INSERT INTO findings (id, session_id, summary, severity, status, created_at, updated_at)"
        " VALUES ('f-1','sib','replica lag is the root cause','major','open',?,?)",
        (cc._utcnow(), cc._utcnow()))
    conn.commit()
    conn.close()
    # same-second publish must still surface (microsecond cursor), and exactly once
    assert "replica lag" in _brief(db, "prompt", "viewer", capsys)
    assert _brief(db, "prompt", "viewer", capsys) == ""


def test_own_findings_not_echoed_back(tmp_path, capsys):
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    _brief(db, "prompt", "me", capsys)
    conn = cc.init_concord(db)
    conn.execute(
        "INSERT INTO findings (id, session_id, summary, severity, status, created_at, updated_at)"
        " VALUES ('f-2','me','my own discovery','info','open',?,?)",
        (cc._utcnow(), cc._utcnow()))
    conn.commit()
    conn.close()
    assert _brief(db, "prompt", "me", capsys) == ""


def test_steal_surfaces_in_victims_delta(tmp_path, capsys):
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:db", "victim", 0, "victim", "", 3600)
    conn.close()
    _brief(db, "prompt", "victim", capsys)  # init cursor
    conn = cc.init_concord(db)
    conn.execute(
        "UPDATE claims SET released_at=?, released_reason='stolen by thief' "
        "WHERE resource='subsystem:db' AND released_at IS NULL", (cc._utcnow(),))
    conn.commit()
    conn.close()
    assert "taken over" in _brief(db, "prompt", "victim", capsys)


# ── baton pass: handoff transfers this session's claims → pool, releases as handed-off ─
#    (--no-handoff on most tests → no real handoff file is written as a side effect)

def _run_handoff(db, monkeypatch, sid="baton-sess", next_steps="", body="", as_json=True,
                 spawn=False):
    import argparse
    import io
    # Clear Grok ambient flags so Claude session identity wins in dual-harness shells.
    monkeypatch.delenv("GROK_AGENT", raising=False)
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    monkeypatch.setattr("sys.stdin", io.StringIO(body))  # deterministic; never blocks/raises
    cc._concord_handoff(argparse.Namespace(
        db=db, skill="", next=next_steps, severity="normal",
        no_handoff=True, no_title=True, spawn=spawn, json=as_json))


def test_handoff_transfers_claims_to_pool_and_releases(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:baton-demo", "baton-sess", 0, "", "mid-repair", 3600)
    cc._try_claim(conn, "node:demo-01", "baton-sess", 0, "", "", 3600)
    conn.close()

    _run_handoff(db, monkeypatch, next_steps="do X")
    capsys.readouterr()

    conn = cc.init_concord(db)
    assert cc._active_claims(conn) == []  # all mine released
    reasons = {r[0]: r[1] for r in conn.execute(
        "SELECT resource, released_reason FROM claims WHERE released_at IS NOT NULL")}
    assert reasons == {"subsystem:baton-demo": "handed-off", "node:demo-01": "handed-off"}
    tasks = conn.execute("SELECT title, resource, status FROM pool_tasks ORDER BY id").fetchall()
    assert tasks == [("baton: subsystem:baton-demo", "subsystem:baton-demo", "open"),
                     ("baton: node:demo-01", "node:demo-01", "open")]
    conn.close()


def test_handoff_released_resource_is_reclaimable(tmp_path, monkeypatch):
    """INVARIANT: handing off a claim frees the resource — a successor can re-claim it
    (the partial-unique index only guards rows with released_at IS NULL)."""
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:db", "baton-sess", 0, "", "", 3600)
    conn.close()
    _run_handoff(db, monkeypatch)
    conn = cc.init_concord(db)
    won, _ = cc._try_claim(conn, "subsystem:db", "successor", 0, "succ", "", 3600)
    assert won
    conn.close()


def test_handoff_only_releases_own_session_claims(tmp_path, monkeypatch):
    """A baton pass must NEVER release a sibling session's claim."""
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:mine", "baton-sess", 0, "", "", 3600)
    cc._try_claim(conn, "subsystem:sibling", "other-sess", 0, "", "", 3600)
    conn.close()
    _run_handoff(db, monkeypatch)
    conn = cc.init_concord(db)
    active = {c["resource"]: c["session_id"] for c in cc._active_claims(conn)}
    assert active == {"subsystem:sibling": "other-sess"}  # sibling untouched, mine handed off
    conn.close()


def test_handoff_claimless_seeds_one_task(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    _run_handoff(db, monkeypatch, next_steps="pick up altdata scoring")
    capsys.readouterr()
    conn = cc.init_concord(db)
    tasks = conn.execute("SELECT resource, status FROM pool_tasks").fetchall()
    assert tasks == [("", "open")]
    conn.close()


def test_handoff_noop_when_nothing_to_hand_off(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    _run_handoff(db, monkeypatch, as_json=False)  # no claims, no --next, empty body
    assert "nothing to hand off" in capsys.readouterr().out
    conn = cc.init_concord(db)
    assert conn.execute("SELECT COUNT(*) FROM pool_tasks").fetchone()[0] == 0
    conn.close()


def _run_handoff_writer_spy(db, monkeypatch, sid="baton-sess", next_steps="", body="",
                            no_handoff=False, ret="/tmp/fake-handoff.md"):
    """Run handoff with the file writer stubbed to a spy — records calls, never touches disk."""
    import argparse
    import io
    calls = []
    monkeypatch.setattr(cc, "_write_handoff", lambda *a, **k: (calls.append(a), ret)[1])
    monkeypatch.delenv("GROK_AGENT", raising=False)
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", sid)
    monkeypatch.setattr("sys.stdin", io.StringIO(body))
    cc._concord_handoff(argparse.Namespace(
        db=db, skill="", next=next_steps, severity="normal",
        no_handoff=no_handoff, no_title=True, spawn=False, json=True))
    return calls


def test_handoff_noop_does_not_invoke_the_writer(tmp_path, monkeypatch, capsys):
    """Regression (verifier #2): a bare handoff with nothing to hand off must NOT call the
    writer — a --next-only write used to create+prune, and now would replace. no_handoff=False
    so the writer WOULD run if reached."""
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    calls = _run_handoff_writer_spy(db, monkeypatch)  # no claims, no next, no body
    capsys.readouterr()
    assert calls == []


def test_handoff_appends_path_after_commit(tmp_path, monkeypatch, capsys):
    """Regression (verifier #3): with real work the writer IS invoked, and its path is appended
    to the seeded baton detail AFTER the claim→pool transfer has committed."""
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:x", "baton-sess", 0, "", "", 3600)
    conn.close()
    calls = _run_handoff_writer_spy(db, monkeypatch, ret="/tmp/fake-handoff.md")
    capsys.readouterr()
    assert len(calls) == 1  # writer invoked exactly once
    conn = cc.init_concord(db)
    assert cc._active_claims(conn) == []  # claim released (committed before the file write)
    detail = conn.execute("SELECT detail FROM pool_tasks WHERE id=1").fetchone()[0]
    assert "handoff: /tmp/fake-handoff.md" in detail
    conn.close()


# ── baton --spawn: launch an inert `claude --bg --permission-mode plan` successor ──────
#    (spawn exec + /dev/tty confirm are always monkeypatched — a unit test never spawns a
#    real session or reads a terminal; the mirror of gaius-baton-watch's step-7 primitive.)

def test_spawn_builds_bg_plan_command():
    """The launch is a plan-mode --bg session hydrated via --append-system-prompt-file — never
    skip-perms, and the opening prompt is the compact baton loader (fresh-floor successor)."""
    name, cmd = cc._build_spawn_cmd("fable", "abcd1234", "/tmp/h.md")
    assert name == "baton:fable:abcd1234"
    assert cmd[cmd.index("--name") + 1] == "baton:fable:abcd1234"
    assert "--bg" in cmd
    assert cmd[cmd.index("--permission-mode") + 1] == "plan"
    assert cmd[cmd.index("--append-system-prompt-file") + 1] == "/tmp/h.md"
    assert cmd[-1] == cc._LOAD_BATON_PROMPT
    assert "--dangerously-skip-permissions" not in cmd  # plan mode, NOT skip-perms
    assert "--model" not in cmd and "--effort" not in cmd  # omitted when unset


def test_bg_id_regex_captures_backgrounded_line():
    assert cc._BG_ID_RE.search("backgrounded · abcd1234 · baton:fable:x").group(1) == "abcd1234"
    assert cc._BG_ID_RE.search("no id in this line") is None


def test_spawn_successor_skipped_without_handoff():
    """No handoff file → nothing to hydrate a plan successor → spawn skipped (never exec'd)."""
    r = cc._spawn_successor("fable", "baton-sess", "", "/tmp")
    assert r["spawned"] is False and "no handoff file" in r["reason"]


def test_spawn_successor_declined_does_not_exec(monkeypatch):
    """prompt-before-spawn: a 'no' at the /dev/tty prompt must NOT exec claude --bg."""
    ran = []
    monkeypatch.setattr(cc, "_confirm_tty", lambda prompt: False)
    monkeypatch.setattr(cc, "_run_spawn", lambda *a, **k: ran.append(a) or "id")
    monkeypatch.setattr(cc, "_stage_spawn_launch", lambda *a, **k: "/tmp/x.launch")
    r = cc._spawn_successor("fable", "baton-sess", "/tmp/h.md", "/tmp")
    assert ran == []  # spawn never exec'd
    assert r["spawned"] is False and "declined" in r["reason"]
    assert r["launch"] == "/tmp/x.launch"


def test_spawn_successor_headless_fails_closed(monkeypatch):
    """No controlling terminal (_confirm_tty → None) → fail closed: no spawn, stage the launch."""
    ran = []
    monkeypatch.setattr(cc, "_confirm_tty", lambda prompt: None)
    monkeypatch.setattr(cc, "_run_spawn", lambda *a, **k: ran.append(a) or "id")
    monkeypatch.setattr(cc, "_stage_spawn_launch", lambda *a, **k: "/tmp/x.launch")
    r = cc._spawn_successor("fable", "baton-sess", "/tmp/h.md", "/tmp")
    assert ran == []
    assert r["spawned"] is False and "headless" in r["reason"]


def test_spawn_successor_confirmed_returns_id(monkeypatch):
    monkeypatch.setattr(cc, "_confirm_tty", lambda prompt: True)
    monkeypatch.setattr(cc, "_run_spawn", lambda name, cmd, cwd: "abcd1234")
    r = cc._spawn_successor("fable", "baton-sess", "/tmp/h.md", "/tmp")
    assert r == {"spawned": True, "name": "baton:fable:baton-se", "id": "abcd1234"}


def test_spawn_successor_spawn_failure_stages_launch(monkeypatch):
    monkeypatch.setattr(cc, "_confirm_tty", lambda prompt: True)
    monkeypatch.setattr(cc, "_run_spawn", lambda *a, **k: None)  # --bg failed
    monkeypatch.setattr(cc, "_stage_spawn_launch", lambda *a, **k: "/tmp/x.launch")
    r = cc._spawn_successor("fable", "baton-sess", "/tmp/h.md", "/tmp")
    assert r["spawned"] is False and "spawn failed" in r["reason"]
    assert r["launch"] == "/tmp/x.launch"


def test_stage_spawn_launch_writes_paste_ready(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))  # Path.home() → tmp on POSIX
    p = cc._stage_spawn_launch("sid123", "baton:fable:sid123", "/tmp/h.md")
    assert p and p.endswith("sid123.launch")
    txt = open(p).read()
    assert "--permission-mode plan" in txt
    assert "--append-system-prompt-file" in txt and "/tmp/h.md" in txt
    assert "--dangerously-skip-permissions" not in txt


def test_handoff_spawn_launches_when_confirmed(tmp_path, monkeypatch, capsys):
    """End-to-end: --spawn wires the prepared handoff path into a --bg plan spawn on confirm."""
    import argparse
    import io
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:x", "baton-sess", 0, "", "", 3600)
    conn.close()
    monkeypatch.setattr(cc, "_write_handoff", lambda *a, **k: "/tmp/fake-handoff.md")
    monkeypatch.setattr(cc, "_confirm_tty", lambda prompt: True)
    seen = {}
    monkeypatch.setattr(cc, "_run_spawn",
                        lambda name, cmd, cwd: seen.update(name=name, cmd=cmd) or "abcd1234")
    monkeypatch.delenv("GROK_AGENT", raising=False)
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "baton-sess")
    monkeypatch.setattr("sys.stdin", io.StringIO("real body"))
    cc._concord_handoff(argparse.Namespace(
        db=db, skill="fable", next="", severity="normal",
        no_handoff=False, no_title=True, spawn=True, json=False))
    out = capsys.readouterr().out
    assert seen["name"] == "baton:fable:baton-se"
    assert "--permission-mode" in seen["cmd"] and "plan" in seen["cmd"]
    assert seen["cmd"][seen["cmd"].index("--append-system-prompt-file") + 1] == "/tmp/fake-handoff.md"
    assert "successor spawned" in out and "abcd1234" in out


def test_handoff_without_spawn_flag_never_launches(tmp_path, monkeypatch):
    """Regression: default handoff (no --spawn) must not touch the spawn path at all."""
    import argparse
    import io
    ran = []
    monkeypatch.setattr(cc, "_run_spawn", lambda *a, **k: ran.append(a))
    monkeypatch.setattr(cc, "_confirm_tty", lambda prompt: ran.append("tty"))
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:x", "baton-sess", 0, "", "", 3600)
    conn.close()
    monkeypatch.delenv("GROK_AGENT", raising=False)
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "baton-sess")
    monkeypatch.setattr("sys.stdin", io.StringIO("body"))
    cc._concord_handoff(argparse.Namespace(
        db=db, skill="", next="", severity="normal",
        no_handoff=True, no_title=True, spawn=False, json=True))
    assert ran == []


def test_write_handoff_skips_existing_when_body_empty(tmp_path, monkeypatch):
    """--next-only / claims-only must not skeletonize a peer HITL file."""
    monkeypatch.setenv("GAIUS_HANDOFF_DIR", str(tmp_path))
    p = tmp_path / "2026-08-18-120000-session.md"
    p.write_text(
        "---\nskill: session\ndate: 2026-08-18\ntime: 00:00 UTC\n"
        "severity: normal\ndestructive_pending: true\n---\n\n"
        "# Session Handoff: session (2026-08-18)\n\nrich-body\n"
    )
    got = cc._write_handoff("session", "do X", "sid", "normal", "")
    assert got == str(p)
    text = p.read_text()
    assert "rich-body" in text
    assert "do X" not in text
    assert "destructive_pending: true" in text


def test_write_handoff_replace_argv_when_body(tmp_path, monkeypatch):
    """A stdin body must pass --replace so a fourth file is not created."""
    import subprocess
    monkeypatch.setenv("GAIUS_HANDOFF_DIR", str(tmp_path))
    (tmp_path / "2026-08-18-120000-session.md").write_text(
        "---\nskill: session\ndate: 2026-08-18\ntime: 00:00 UTC\n"
        "severity: normal\ndestructive_pending: true\n---\n\nold\n"
    )
    seen = {}

    class R:
        stdout = f"Handoff written: {tmp_path}/2026-08-18-120000-session.md\n"
        stderr = ""

    def fake_run(cmd, **kw):
        seen["cmd"] = cmd
        seen["input"] = kw.get("input")
        return R()

    monkeypatch.setattr(subprocess, "run", fake_run)
    # _write_handoff gates on os.path.exists(exe), so `which` must resolve to a file
    # that really is on disk. Point it at a stub under tmp_path: pointing it at the
    # maintainer's own ~/.local/bin made the test pass only on a box where the tool
    # was installed, and fail everywhere else — including the published mirror's CI.
    stub = tmp_path / "gaius-session-handoff"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    monkeypatch.setattr("shutil.which", lambda n: str(stub))
    got = cc._write_handoff("session", "", "sid", "normal", "## Next\n- [ ] x\n")
    assert got.endswith("2026-08-18-120000-session.md")
    assert "--replace" in seen["cmd"]
    assert "--new" not in seen["cmd"]
    assert "## Next" in seen["input"]


# ── prompt-delta: peer CLAIM acquisition (2026-07-27 gap) ───────────────────────────
# Before this, the delta carried findings + steals but never a peer ACQUIRING a lane.
# The full roster renders only at --scope session-start, so a claim created after a
# session started was invisible to it forever. Observed live: one session worked a
# subsystem lane for ~1h while a peer held the claim; nothing surfaced.

def test_peer_claim_surfaces_in_prompt_delta(tmp_path, capsys):
    """The load-bearing case: peer claims a lane AFTER my session started."""
    import os
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    assert _brief(db, "prompt", "viewer", capsys) == ""  # cursor init
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:payments-audit", "peer", os.getpid(), "ansible-6c", "", 3600)
    conn.close()
    out = _brief(db, "prompt", "viewer", capsys)
    assert "peer claimed subsystem:payments-audit" in out
    assert "ansible-6c" in out
    assert _brief(db, "prompt", "viewer", capsys) == ""  # delivered exactly once


def test_claim_renewal_does_not_reannounce(tmp_path, capsys):
    """Claim renewals re-touch created_at on a sliding TTL; a created_at-keyed delta would spam
    the lane forever. first_claimed_at must be immune to renewal."""
    import os
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    _brief(db, "prompt", "viewer", capsys)
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:drbd", "peer", os.getpid(), "sib", "", 1200)
    conn.close()
    assert "peer claimed subsystem:drbd" in _brief(db, "prompt", "viewer", capsys)
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:drbd", "peer", os.getpid(), "sib", "renew", 1200)  # renewal
    first, created = conn.execute(
        "SELECT first_claimed_at, created_at FROM claims WHERE resource='subsystem:drbd'").fetchone()
    conn.close()
    assert created >= first
    assert _brief(db, "prompt", "viewer", capsys) == ""  # renewal is NOT a new claim


def test_dead_holder_claim_not_announced(tmp_path, capsys):
    """A ghost lease must not be announced — the reaper will collect it."""
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    _brief(db, "prompt", "viewer", capsys)
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:ghost", "peer", 999999, "dead-sib", "", 3600)
    conn.close()
    assert _brief(db, "prompt", "viewer", capsys) == ""


def test_own_claim_not_self_announced(tmp_path, capsys):
    import os
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    _brief(db, "prompt", "viewer", capsys)
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:mine", "viewer", os.getpid(), "viewer", "", 3600)
    conn.close()
    assert "subsystem:mine" not in _brief(db, "prompt", "viewer", capsys)


def test_first_claimed_at_migration_backfills(tmp_path):
    """Pre-existing DBs must backfill first_claimed_at, else every old claim
    re-announces once as 'new' after the upgrade."""
    import sqlite3
    db = str(tmp_path / "legacy.db")
    conn = sqlite3.connect(db)
    conn.execute("""CREATE TABLE claims (id INTEGER PRIMARY KEY AUTOINCREMENT,
        resource TEXT NOT NULL, session_id TEXT NOT NULL, pid INTEGER DEFAULT 0,
        holder TEXT DEFAULT '', note TEXT DEFAULT '', created_at TEXT NOT NULL,
        ttl_sec INTEGER NOT NULL DEFAULT 14400, released_at TEXT,
        released_reason TEXT DEFAULT '')""")
    conn.execute("INSERT INTO claims (resource, session_id, created_at, ttl_sec) "
                 "VALUES ('subsystem:old','s',?,3600)", (cc._utcnow(),))
    conn.commit(); conn.close()
    conn = cc.init_concord(db)
    first, created = conn.execute(
        "SELECT first_claimed_at, created_at FROM claims").fetchone()
    conn.close()
    assert first is not None and first == created


def test_prompt_delta_retains_overflow_past_the_cap(tmp_path, capsys):
    """>6 sibling findings in ONE prompt-interval must not be silently dropped.

    Regression for the 2026-07-27 lossy-cursor bug: the cursor was advanced to `now`
    BEFORE the capped fetch, so rows past LIMIT 6 were never emitted by any surface.
    Fails on the old code — the second delta came back empty and 3 findings vanished.
    """
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    assert _brief(db, "prompt", "viewer", capsys) == ""  # init cursor silently

    conn = cc.init_concord(db)
    for i in range(9):
        conn.execute(
            "INSERT INTO findings (id, session_id, summary, severity, status,"
            " created_at, updated_at) VALUES (?,'sib',?,'info','open',?,?)",
            (f"f-{i:02d}", f"finding number {i}", cc._utcnow(), cc._utcnow()))
    conn.commit()
    conn.close()

    seen, out = [], None
    for _ in range(4):  # drain across successive prompts
        out = _brief(db, "prompt", "viewer", capsys)
        if not out:
            break
        seen += [i for i in range(9) if f"finding number {i}" in out]

    assert sorted(set(seen)) == list(range(9)), f"dropped: {set(range(9)) - set(seen)}"
    assert _brief(db, "prompt", "viewer", capsys) == ""  # and still terminates


# ── multi-harness roster (Grok via active_sessions.json — Gap 48 residual 2026-07-29) ─

def test_read_grok_registry_from_active_sessions(tmp_path, monkeypatch):
    import json
    import os
    active = tmp_path / "active_sessions.json"
    active.write_text(json.dumps([
        {"session_id": "grok-aaa", "pid": os.getpid(), "cwd": "/tmp/ws",
         "opened_at": "2026-07-29T00:00:00Z"},
        {"session_id": "grok-dead", "pid": 999999999, "cwd": "/tmp/ws",
         "opened_at": "2026-07-29T00:00:00Z"},
    ]))
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(active))
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    # no Claude dir → empty claude half
    rows = cc._read_registry()
    by_id = {r["sessionId"]: r for r in rows}
    assert "grok-aaa" in by_id
    assert by_id["grok-aaa"]["harness"] == "grok"
    assert by_id["grok-aaa"]["alive"] is True
    assert by_id["grok-dead"]["alive"] is False
    assert by_id["grok-aaa"]["name"].startswith("grok:")  # no summary.json → fallback


def _opencode_db(path, rows):
    """session_v2 as OpenCode 2.6.7 writes it (the columns read here, plus title/directory)."""
    import sqlite3
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE session_v2 (id TEXT, parent_id TEXT, title TEXT, directory TEXT, "
                 "time_updated INT, time_archived INT, time_busy INT, time_idle INT)")
    conn.executemany("INSERT INTO session_v2 VALUES (?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def _only_opencode(tmp_path, monkeypatch, rows):
    db = tmp_path / "opencode.db"
    _opencode_db(db, rows)
    monkeypatch.setenv("GAIUS_OPENCODE_DB", str(db))
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(tmp_path / "no-grok"))
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")


def test_opencode_sessions_are_live_on_activity_without_title_or_folder(tmp_path, monkeypatch):
    import json
    import time
    now = int(time.time() * 1000)
    hour = 3600 * 1000
    title, folder = "attack the login page", "/x/eval-runs/secret-target"
    _only_opencode(tmp_path, monkeypatch, [
        ("ses_busy00000001", None, title, folder, now, None, now, now - 5000),
        ("ses_idle00000002", None, title, folder, now - hour, None, now - 2 * hour, now - hour),
        ("ses_died00000006", None, title, folder, now - 3 * hour, None, now - 3 * hour, None),
        ("ses_old000000003", None, title, folder, now - 5 * hour, None, None, None),
        ("ses_child0000004", "ses_busy00000001", title, folder, now, None, now, None),
        ("ses_gone00000005", None, title, folder, now, now, None, None),
    ])
    live = {j["sessionId"]: j for j in cc._live_sessions()}
    assert {k: j["status"] for k, j in live.items()} == {
        "ses_busy00000001": "busy", "ses_idle00000002": "idle", "ses_died00000006": "unknown"}
    assert live["ses_busy00000001"]["harness"] == "opencode"
    dump = json.dumps(list(live.values()))
    assert title not in dump and "secret-target" not in dump


def test_unreadable_opencode_db_does_not_blank_the_roster(tmp_path, monkeypatch):
    import json
    import os
    _only_opencode(tmp_path, monkeypatch, [])
    (tmp_path / "opencode.db").write_text("not a database")
    active = tmp_path / "active.json"
    active.write_text(json.dumps([{"session_id": "grok-x", "pid": os.getpid(), "cwd": "/x"}]))
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(active))
    assert [j["sessionId"] for j in cc._live_sessions()] == ["grok-x"]


def test_read_registry_merges_claude_and_grok(tmp_path, monkeypatch):
    import json
    import os
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    (claude_dir / f"{os.getpid()}.json").write_text(json.dumps({
        "pid": os.getpid(), "sessionId": "claude-sid-1", "name": "ansible-ab",
        "status": "idle", "cwd": "/tmp/my-memory",
    }))
    active = tmp_path / "active.json"
    active.write_text(json.dumps([
        {"session_id": "grok-sid-1", "pid": os.getpid(), "cwd": "/tmp/my-memory",
         "opened_at": "2026-07-29T00:00:00Z"},
    ]))
    monkeypatch.setattr(cc, "SESSIONS_DIR", claude_dir)
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(active))
    rows = cc._read_registry()
    harnesses = {r["sessionId"]: r["harness"] for r in rows}
    assert harnesses.get("claude-sid-1") == "claude"
    assert harnesses.get("grok-sid-1") == "grok"


def test_self_session_prefers_grok_env(tmp_path, monkeypatch):
    import json
    import os
    active = tmp_path / "active.json"
    active.write_text(json.dumps([
        {"session_id": "grok-self", "pid": os.getpid(), "cwd": "/tmp",
         "opened_at": "2026-07-29T00:00:00Z"},
    ]))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.setenv("GROK_SESSION_ID", "grok-self")
    monkeypatch.setenv("GROK_AGENT", "1")
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(active))
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    sid, pid, name = cc._self_session()
    assert sid == "grok-self"
    assert pid == os.getpid()


def test_self_session_pid_ancestry_when_no_env(tmp_path, monkeypatch):
    """Grok tool shells often lack GROK_SESSION_ID — match active_sessions via /proc."""
    import json
    import os
    active = tmp_path / "active.json"
    # Register a parent of this process as the Grok session pid so ancestry hits.
    parent = os.getppid()
    active.write_text(json.dumps([
        {"session_id": "grok-via-ppid", "pid": parent, "cwd": "/tmp",
         "opened_at": "2026-07-29T00:00:00Z"},
    ]))
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.setenv("GROK_AGENT", "1")
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(active))
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    sid, pid, _name = cc._self_session()
    assert sid == "grok-via-ppid"
    assert pid == parent


def test_registry_live_keeps_unknown_liveness():
    assert cc._registry_live({"alive": True}) is True
    assert cc._registry_live({"alive": None}) is True
    assert cc._registry_live({"alive": False}) is False
    assert cc._registry_live({}) is True  # missing key → unknown, not dead


def test_live_sessions_filters_dead_and_harness(tmp_path, monkeypatch):
    """DRY helper: live-only, optional harness filter (the baton uses harness=claude)."""
    import json
    import os
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    (claude_dir / f"{os.getpid()}.json").write_text(json.dumps({
        "pid": os.getpid(), "sessionId": "claude-live", "name": "live",
        "status": "idle", "cwd": "/tmp",
    }))
    (claude_dir / "dead.json").write_text(json.dumps({
        "pid": 999999999, "sessionId": "claude-dead", "name": "dead",
        "status": "idle", "cwd": "/tmp",
    }))
    active = tmp_path / "active.json"
    active.write_text(json.dumps([
        {"session_id": "grok-live", "pid": os.getpid(), "cwd": "/tmp",
         "opened_at": "2026-07-29T00:00:00Z"},
    ]))
    monkeypatch.setattr(cc, "SESSIONS_DIR", claude_dir)
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(active))

    all_live = {r["sessionId"] for r in cc._live_sessions()}
    assert "claude-live" in all_live
    assert "grok-live" in all_live
    assert "claude-dead" not in all_live

    claude_only = {r["sessionId"] for r in cc._live_sessions(harness="claude")}
    assert claude_only == {"claude-live"}

    grok_only = {r["sessionId"] for r in cc._live_sessions(harness="grok")}
    assert grok_only == {"grok-live"}


def test_env_sid_not_in_registry_uses_pid_zero_not_ppid(tmp_path, monkeypatch):
    """Unregistered env sid must not poison claims with a short-lived tool ppid."""
    import json
    active = tmp_path / "active.json"
    active.write_text(json.dumps([]))
    monkeypatch.setenv("GROK_SESSION_ID", "ghost-sid-xyz")
    monkeypatch.setenv("GROK_AGENT", "1")
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(active))
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    sid, pid, _name = cc._self_session()
    assert sid == "ghost-sid-xyz"
    assert pid == 0


def test_grok_agent_ignores_leaked_claude_env_for_ancestry(tmp_path, monkeypatch):
    """Under GROK_AGENT, CLAUDE_CODE_SESSION_ID is ignored; ancestry finds Grok."""
    import json
    import os
    parent = os.getppid()
    active = tmp_path / "active.json"
    active.write_text(json.dumps([
        {"session_id": "real-grok", "pid": parent, "cwd": "/tmp",
         "opened_at": "2026-07-29T00:00:00Z"},
    ]))
    monkeypatch.setenv("GROK_AGENT", "1")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "leaked-claude-sid")
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.delenv("CLAUDE_SESSION_ID", raising=False)
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(active))
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    sid, pid, _name = cc._self_session()
    assert sid == "real-grok"
    assert pid == parent


def test_claude_env_sid_unregistered_uses_pid_zero(tmp_path, monkeypatch):
    """Claude handoff/claim path: env sid without registry row keeps sid, pid=0."""
    monkeypatch.delenv("GROK_AGENT", raising=False)
    monkeypatch.delenv("GROK_SESSION_ID", raising=False)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "baton-sess")
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(tmp_path / "missing-active.json"))
    sid, pid, _name = cc._self_session()
    assert sid == "baton-sess"
    assert pid == 0


# ── harness adapters: the roster's harness list is data, not a pair of calls ──

def _write_cfg(tmp_path, monkeypatch, harnesses):
    import yaml
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"concord": {"harnesses": harnesses}}))
    monkeypatch.setenv("GAIUS_CONFIG", str(cfg))
    return cfg


def test_config_declared_harness_joins_the_registry(tmp_path, monkeypatch):
    """A harness nobody wrote a reader for still reaches the roster."""
    import json
    import os
    reg = tmp_path / "codex-live.json"
    reg.write_text(json.dumps([
        {"id": "cdx-1", "thread_name": "Assess TUI gaps", "pid": os.getpid(),
         "cwd": "/tmp/ws", "updated_at": "2026-09-17T12:42:21.946088107Z"},
    ]))
    _write_cfg(tmp_path, monkeypatch, [
        {"name": "codex", "shape": "json-list", "path": str(reg)},
    ])
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(tmp_path / "no-grok"))
    by_id = {r["sessionId"]: r for r in cc._read_registry()}
    assert by_id["cdx-1"]["harness"] == "codex"
    assert by_id["cdx-1"]["name"] == "Assess TUI gaps"
    assert by_id["cdx-1"]["alive"] is True
    # 9-digit fraction must survive: %f tops out at 6 and a row that fails to
    # parse reads as timestamp-less, which a freshness rule scores as dead.
    assert cc._parse_ts(by_id["cdx-1"]["updatedAt"]) is not None


def test_pidless_harness_is_judged_on_freshness_not_unknown_pid(tmp_path, monkeypatch):
    """liveness:none must NOT inherit _pid_alive's "unknown is not dead"."""
    import json
    reg = tmp_path / "index.jsonl"
    stale = "2020-01-01T00:00:00Z"
    reg.write_text("\n".join([
        json.dumps({"id": "fresh", "thread_name": "now", "updated_at": cc._utcnow()}),
        json.dumps({"id": "old", "thread_name": "ancient", "updated_at": stale}),
        json.dumps({"id": "undated", "thread_name": "no ts"}),
    ]))
    _write_cfg(tmp_path, monkeypatch, [
        {"name": "codex", "shape": "jsonl", "path": str(reg), "liveness": "none"},
    ])
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(tmp_path / "no-grok"))
    assert {r["sessionId"] for r in cc._read_registry()} == {"fresh", "old", "undated"}
    live = {r["sessionId"] for r in cc._live_sessions()}
    assert live == {"fresh"}, f"a thread index must not read as an immortal roster: {live}"


def test_config_entry_replaces_a_builtin_harness(tmp_path, monkeypatch):
    """A harness whose layout changes is correctable without a release."""
    import json
    import os
    reg = tmp_path / "grok-new.json"
    reg.write_text(json.dumps([
        {"session_id": "grok-relocated", "pid": os.getpid(), "cwd": "/tmp/ws",
         "opened_at": "2026-09-17T00:00:00Z"},
    ]))
    old = tmp_path / "grok-old.json"
    old.write_text(json.dumps([
        {"session_id": "grok-stale-path", "pid": os.getpid(), "cwd": "/tmp/ws",
         "opened_at": "2026-09-17T00:00:00Z"},
    ]))
    _write_cfg(tmp_path, monkeypatch, [
        {"name": "grok", "shape": "json-list", "path": str(reg)},
    ])
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(old))
    ids = {r["sessionId"] for r in cc._read_registry()}
    assert ids == {"grok-relocated"}
    assert [a["name"] for a in cc._harness_adapters()].count("grok") == 1


def test_one_broken_adapter_does_not_blank_the_roster(tmp_path, monkeypatch):
    """A sibling you cannot see reads exactly like a sibling that is not there."""
    import json
    import os
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    (claude_dir / f"{os.getpid()}.json").write_text(json.dumps({
        "pid": os.getpid(), "sessionId": "claude-survivor", "name": "ansible-ab",
        "status": "idle", "cwd": "/tmp/ws",
    }))
    broken = tmp_path / "broken.json"
    broken.write_text("{ this is not json")
    _write_cfg(tmp_path, monkeypatch, [
        {"name": "codex", "shape": "json-list", "path": str(broken)},
        {"name": "ghost", "shape": "json-list", "path": str(tmp_path / "absent.json")},
    ])
    monkeypatch.setattr(cc, "SESSIONS_DIR", claude_dir)
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(tmp_path / "no-grok"))
    assert {r["sessionId"] for r in cc._read_registry()} == {"claude-survivor"}


def test_no_config_leaves_builtin_behaviour_identical(tmp_path, monkeypatch):
    """The refactor is a seam, not a behaviour change, when nothing declares a harness."""
    import json
    import os
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    (claude_dir / f"{os.getpid()}.json").write_text(json.dumps({
        "pid": os.getpid(), "sessionId": "c1", "name": "n", "status": "idle", "cwd": "/w",
    }))
    active = tmp_path / "active.json"
    active.write_text(json.dumps([
        {"session_id": "g1", "pid": os.getpid(), "cwd": "/w",
         "opened_at": "2026-07-29T00:00:00Z"},
    ]))
    monkeypatch.setenv("GAIUS_CONFIG", str(tmp_path / "absent-config.yaml"))
    monkeypatch.setattr(cc, "SESSIONS_DIR", claude_dir)
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(active))
    assert [a["name"] for a in cc._harness_adapters()] == ["claude", "grok", "opencode", "agy"]
    assert {r["sessionId"]: r["harness"] for r in cc._read_registry()} == {
        "c1": "claude", "g1": "grok"}


# ── expired tail: context on the roster, never an answer to "is this seat taken" ─

def _codex_index(tmp_path, rows):
    import json
    reg = tmp_path / "index.jsonl"
    reg.write_text("\n".join(json.dumps(r) for r in rows))
    return reg


def test_hook_mapped_codex_remains_addressable_after_index_ages_out(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    pid = os.getpid()
    marker = tmp_path / str(pid)
    monkeypatch.setattr(cc, "PID_MAP_DIR", tmp_path)
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(tmp_path / "no-grok"))
    old = cc._utc_ago(7 * 3600)
    index = _codex_index(tmp_path, [
        {"id": "review", "thread_name": "session", "updated_at": old},
        {"id": "closed", "thread_name": "gone", "updated_at": old},
    ])
    _write_cfg(tmp_path, monkeypatch, [
        {"name": "codex", "shape": "jsonl", "path": str(index), "liveness": "none"},
    ])
    before = index.read_bytes()
    marker.write_text("review")
    assert cc._live_sessions("codex") == []  # a different process owns this PID
    comm = Path(f"/proc/{pid}/comm").read_text().strip()
    monkeypatch.setattr(cc, "_harness_kind", lambda s: "codex" if s == comm else "")
    (tmp_path / "999999999").write_text("closed")  # dead process
    (tmp_path / "not-a-pid").write_text("closed")
    (row,) = cc._live_sessions("codex")
    assert row["pid"] == pid and row["sessionId"] == "review"
    assert cc._resolve_recipient("session", "other")[0] == "review"
    assert [r["sessionId"] for r in cc._recent_expired()] == ["closed"]
    os.utime(marker, (1, 1))  # PID reused by a later process of the same kind
    assert not cc._live_sessions("codex")
    assert not cc._pid_map_session({}, chain=[pid])
    assert index.read_bytes() == before


def test_append_only_codex_index_uses_newest_record(tmp_path, monkeypatch):
    stale = cc._utc_ago(7 * 3600)
    latest = cc._utcnow()
    index = _codex_index(tmp_path, [
        {"id": "same", "thread_name": "original", "updated_at": stale},
        {"id": "same", "thread_name": "renamed", "updated_at": latest},
        {"id": "same", "thread_name": "outdated", "updated_at": stale},
        {"id": "same", "thread_name": "corrupt", "updated_at": "unknown"},
    ])
    _write_cfg(tmp_path, monkeypatch, [
        {"name": "codex", "shape": "jsonl", "path": str(index), "liveness": "none"},
    ])
    (row,) = cc._live_sessions("codex")
    assert row["name"] == "renamed"


def test_expired_tail_is_capped_and_newest_first(tmp_path, monkeypatch):
    stale = ["2020-01-01T00:00:00Z", "2021-01-01T00:00:00Z",
             "2022-01-01T00:00:00Z", "2023-01-01T00:00:00Z"]
    reg = _codex_index(tmp_path, [
        {"id": f"old-{i}", "thread_name": f"t{i}", "updated_at": ts}
        for i, ts in enumerate(stale)
    ])
    _write_cfg(tmp_path, monkeypatch, [
        {"name": "codex", "shape": "jsonl", "path": str(reg), "liveness": "none"},
    ])
    import yaml
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"concord": {
        "keep_expired": 2,
        "harnesses": [{"name": "codex", "shape": "jsonl",
                       "path": str(reg), "liveness": "none"}]}}))
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(tmp_path / "no-grok"))
    tail = cc._recent_expired()
    assert [r["sessionId"] for r in tail] == ["old-3", "old-2"], tail


def test_expired_tail_never_leaks_into_live_sessions(tmp_path, monkeypatch):
    """The tail is display only — claim reaping must not see it."""
    reg = _codex_index(tmp_path, [
        {"id": "fresh", "thread_name": "now", "updated_at": cc._utcnow()},
        {"id": "gone", "thread_name": "old", "updated_at": "2020-01-01T00:00:00Z"},
    ])
    _write_cfg(tmp_path, monkeypatch, [
        {"name": "codex", "shape": "jsonl", "path": str(reg), "liveness": "none"},
    ])
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(tmp_path / "no-grok"))
    live = {r["sessionId"] for r in cc._live_sessions()}
    tail = {r["sessionId"] for r in cc._recent_expired()}
    assert live == {"fresh"}
    assert tail == {"gone"}
    assert not (live & tail), "a lease must not outlive the worker holding it"


def test_keep_expired_zero_disables_the_tail(tmp_path, monkeypatch):
    import yaml
    reg = _codex_index(tmp_path, [
        {"id": "gone", "thread_name": "old", "updated_at": "2020-01-01T00:00:00Z"},
    ])
    cfg = tmp_path / "config.yaml"
    cfg.write_text(yaml.safe_dump({"concord": {
        "keep_expired": 0,
        "harnesses": [{"name": "codex", "shape": "jsonl",
                       "path": str(reg), "liveness": "none"}]}}))
    monkeypatch.setenv("GAIUS_CONFIG", str(cfg))
    monkeypatch.setattr(cc, "SESSIONS_DIR", tmp_path / "no-claude")
    monkeypatch.setenv("GAIUS_GROK_ACTIVE_SESSIONS", str(tmp_path / "no-grok"))
    assert cc._recent_expired() == []


# ── finding add: write-time truncation must be visible to the author ───────────────

def test_finding_add_warns_on_overlength_summary(tmp_path, capsys):
    """SUMMARY_LIMIT is a storage cap. An over-length --summary still stores the
    slice, but the author must be told: stderr names original vs stored length,
    and --json grows truncated/original_len. The pull path stays silent."""
    import json
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    original_len = cc.SUMMARY_LIMIT + 40
    summary = "x" * original_len
    cc.cmd_concord(["--db", db, "finding", "add", "--json", "--summary", summary])
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["truncated"] is True
    assert payload["original_len"] == original_len
    assert str(original_len) in captured.err
    assert str(cc.SUMMARY_LIMIT) in captured.err
    conn = cc.init_concord(db)
    stored = conn.execute(
        "SELECT summary FROM findings WHERE id=?", (payload["id"],)).fetchone()[0]
    conn.close()
    assert len(stored) == cc.SUMMARY_LIMIT


# ── finding-publish doorbell (_notify_targets), 2026-09-21 ──────────────────────────
# A finding that matters to ONE sibling used to reach them only on their next board
# read, which is unbounded for a parked session (no hooks fire) and ~1,300 findings
# deep for everyone else. These pin the addressing half: who to ring, and — just as
# importantly — who NOT to.

def test_notify_includes_the_exact_claim_holder(tmp_path):
    """REGRESSION GUARD. _overlapping_claims SKIPS an exact resource match by design
    (it hunts near-miss spellings the UNIQUE index cannot see). Building notification
    on it alone silently drops the single most important target — the sibling holding
    exactly the repo being filed against. This is the bug this test exists for."""
    conn = cc.init_concord(str(tmp_path / "c.db"))
    cc._try_claim(conn, "subsystem:detonate-api", "A", 0, "sessA", "", 3600)
    got = cc._notify_targets(conn, "detonate-api", [], "me")
    assert [t["holder"] for t in got] == ["sessA"]
    assert got[0]["shared"] == ["exact"]


def test_notify_includes_near_miss_spelling(tmp_path):
    conn = cc.init_concord(str(tmp_path / "c.db"))
    cc._try_claim(conn, "subsystem:detonate-scanner", "B", 0, "sessB", "", 3600)
    got = cc._notify_targets(conn, "detonate-api", [], "me")
    assert [t["holder"] for t in got] == ["sessB"]
    assert got[0]["shared"] == ["detonate"]


def test_notify_excludes_unrelated_and_self(tmp_path):
    """The whole point of gating on overlap: a board this deep cannot afford to ring
    everyone. An unrelated lane, and the publisher's own claim, must stay silent."""
    conn = cc.init_concord(str(tmp_path / "c.db"))
    cc._try_claim(conn, "subsystem:chainwatch", "C", 0, "sessC", "", 3600)
    cc._try_claim(conn, "subsystem:detonate-api", "me", 0, "myself", "", 3600)
    assert cc._notify_targets(conn, "detonate-api", [], "me") == []


def test_notify_dedupes_a_session_holding_two_matching_claims(tmp_path):
    conn = cc.init_concord(str(tmp_path / "c.db"))
    cc._try_claim(conn, "subsystem:detonate-api", "D", 0, "sessD", "", 3600)
    cc._try_claim(conn, "subsystem:detonate-scanner", "D", 0, "sessD", "", 3600)
    got = cc._notify_targets(conn, "detonate-api", [], "me")
    assert len(got) == 1 and got[0]["holder"] == "sessD"


def test_notify_is_empty_without_a_repo(tmp_path):
    """--repo is optional on `finding add`; with nothing to match on, ring nobody
    rather than falling back to a broadcast."""
    conn = cc.init_concord(str(tmp_path / "c.db"))
    cc._try_claim(conn, "subsystem:detonate-api", "E", 0, "sessE", "", 3600)
    assert cc._notify_targets(conn, "", [], "me") == []


def test_notify_severity_gate_and_optout(tmp_path, capsys):
    """End-to-end through the CLI: only major/critical ring, and --no-notify wins."""
    import argparse
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    cc._try_claim(conn, "subsystem:detonate-api", "F", 0, "sessF", "", 3600)
    conn.close()

    def publish(sev, no_notify=False):
        cc._concord_finding_add(argparse.Namespace(
            db=db, summary="x", files="", severity=sev, repo="detonate-api",
            no_notify=no_notify, json=False))
        return capsys.readouterr().out

    assert "RING THESE SESSIONS" in publish("major")
    assert "RING THESE SESSIONS" in publish("critical")
    assert "RING THESE SESSIONS" not in publish("info")
    assert "RING THESE SESSIONS" not in publish("minor")
    assert "RING THESE SESSIONS" not in publish("major", no_notify=True)


def test_notify_never_costs_the_finding(tmp_path, capsys):
    """The finding is committed BEFORE targets are resolved. Even if notification
    blows up, the publish must stand — an advisory must never be able to eat data."""
    import argparse
    db = str(tmp_path / "c.db")
    cc.init_concord(db).close()
    orig = cc._notify_targets
    cc._notify_targets = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        cc._concord_finding_add(argparse.Namespace(
            db=db, summary="survives", files="", severity="major",
            repo="detonate-api", no_notify=False, json=False))
    finally:
        cc._notify_targets = orig
    assert "finding published" in capsys.readouterr().out
    conn = cc.init_concord(db)
    assert conn.execute("SELECT COUNT(*) FROM findings").fetchone()[0] == 1
    conn.close()


# ── finding expire: open findings close themselves unless someone owns them ─────────
# J 2026-11-26 ("Findings expire or get an owner"): nothing closed an open finding, so the
# board held ~2,000 of them behind a newest-N list. An open finding untouched for its
# severity's TTL (info 7d, minor 14d) goes stale; major, critical, reviewing and unknown
# severities never do. Major did (30d) until 2026-12-24: the timer had closed 657 unchecked ones.

from datetime import datetime, timedelta, timezone

from tests.test_concord_bus import A, B, LOCAL, FakeConcord

_DAY = 86400


def _expiry_db(tmp_path, *rows):
    """rows: (id, severity, status, created_at, updated_at). Returns the db path."""
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    for fid, sev, status, created, updated in rows:
        conn.execute(
            "INSERT INTO findings (id, session_id, summary, severity, status, created_at, "
            "updated_at) VALUES (?,?,?,?,?,?,?)",
            (fid, "sib", f"finding {fid}", sev, status, created, updated))
    conn.commit()
    conn.close()
    return db


def _expire(db, apply=False):
    return cc.cmd_concord(["--db", db, "finding", "expire"] + (["--apply"] if apply else []))


def _rows(db):
    conn = cc.init_concord(db)
    out = {r[0]: r[1:] for r in conn.execute(
        "SELECT id, status, reviewer, updated_at FROM findings")}
    conn.close()
    return out


def _snapshot(db):
    conn = cc.init_concord(db)
    out = conn.execute("SELECT * FROM findings ORDER BY id").fetchall()
    conn.close()
    return out


@pytest.mark.parametrize("sev, days", [("info", 7), ("minor", 14)])
def test_finding_expire_each_tier_at_its_ttl_and_not_a_day_before(tmp_path, capsys, sev, days):
    at = cc._utc_ago(days * _DAY)
    early = cc._utc_ago((days - 1) * _DAY)
    db = _expiry_db(tmp_path, ("at-ttl", sev, "open", at, at),
                    ("day-early", sev, "open", early, early))
    assert _expire(db, apply=True) == 0
    rows = _rows(db)
    assert rows["at-ttl"][:2] == ("stale", "auto-expire")
    assert rows["at-ttl"][2] > at  # updated_at stamped now
    assert rows["day-early"] == ("open", "", early)
    assert f"{sev} 1 (>={days}d)" in capsys.readouterr().out
    # The boundary is the TTL itself, not a day-rounded age: one second short stays open.
    t0 = datetime(2026, 10, 1, tzinfo=timezone.utc)
    conn = cc.init_concord(db)
    conn.execute("UPDATE findings SET status='open', created_at=?, updated_at=?",
                 ("2026-10-01T00:00:00.000000Z",) * 2)
    ttl = timedelta(days=days)
    assert cc._expire_plan(conn, now=t0 + ttl - timedelta(seconds=1))[0] == []
    assert len(cc._expire_plan(conn, now=t0 + ttl)[0]) == 2
    conn.close()


def test_finding_expire_never_touches_serious_reviewing_or_unknown(tmp_path):
    old = cc._utc_ago(400 * _DAY)
    rows = [("crit", "critical", "open"), ("major", "major", "open"), ("rev-info", "info", "reviewing"),
            ("rev-major", "major", "reviewing"), ("unknown", "urgent", "open"),
            ("blank", "", "open"), ("null-sev", None, "open"),
            ("confirmed", "info", "confirmed"), ("refuted", "info", "refuted"),
            ("stale", "info", "stale")]
    db = _expiry_db(tmp_path, *[(f, s, st, old, old) for f, s, st in rows],
                    # a timestamp that does not parse keeps the row open, even beside an
                    # old one that does (it may be a reopen in a format this cannot read)
                    ("bad-ts", "info", "open", "last tuesday", "last tuesday"),
                    ("half-bad", "info", "open", old, "last tuesday"))
    before = _snapshot(db)
    conn = cc.init_concord(db)
    assert cc._expire_plan(conn)[0] == []  # not even planned, whatever the UPDATE guards
    conn.close()
    assert _expire(db, apply=True) == 0
    assert _snapshot(db) == before


def test_finding_expire_reads_the_clusters_nanosecond_timestamps(tmp_path):
    """A finding pulled from the cluster keeps the server's timestamp, which can carry
    nanoseconds (one such row was on the live board 11-26). It must still expire."""
    ns = "2026-09-17T03:11:15.495911044Z"
    db = _expiry_db(tmp_path, ("pulled", "info", "open", ns, ns))
    assert _expire(db, apply=True) == 0
    assert _rows(db)["pulled"][0] == "stale"


def test_finding_expire_reopen_restarts_the_clock(tmp_path):
    old = cc._utc_ago(40 * _DAY)
    db = _expiry_db(tmp_path, ("f-reopen", "info", "open", old, old))
    _expire(db, apply=True)
    assert _rows(db)["f-reopen"][0] == "stale"
    cc.cmd_concord(["--db", db, "finding", "review", "f-reopen", "--status", "open",
                    "--reviewer", "J"])
    _expire(db, apply=True)  # the next nightly, right after the reopen
    status, reviewer, reopened = _rows(db)["f-reopen"]
    assert (status, reviewer) == ("open", "J")
    # created_at is still 40 days back; only a full TTL after the reopen expires it again.
    t = cc._parse_ts(reopened)
    conn = cc.init_concord(db)
    assert cc._expire_plan(conn, now=t + timedelta(days=7) - timedelta(seconds=1))[0] == []
    assert [p[0] for p in cc._expire_plan(conn, now=t + timedelta(days=7))[0]] == ["f-reopen"]
    conn.close()


def test_finding_expire_dry_run_changes_nothing(tmp_path, capsys):
    old = cc._utc_ago(90 * _DAY)
    db = _expiry_db(tmp_path, *[(f"f-{s}", s, "open", old, old)
                                for s in ("info", "minor", "major", "critical")])
    before = _snapshot(db)
    assert _expire(db) == 0
    out = capsys.readouterr().out
    assert "2 of 4 open finding(s) past their TTL" in out and "dry run" in out
    assert _snapshot(db) == before


def test_finding_expire_apply_twice_is_idempotent(tmp_path, capsys):
    old = cc._utc_ago(90 * _DAY)
    fresh = cc._utcnow()
    db = _expiry_db(tmp_path, ("old-info", "info", "open", old, old),
                    ("old-minor", "minor", "open", old, old),
                    ("fresh-info", "info", "open", fresh, fresh))
    _expire(db, apply=True)
    after_first = _snapshot(db)
    assert {k: v[0] for k, v in _rows(db).items()} == {
        "old-info": "stale", "old-minor": "stale", "fresh-info": "open"}
    capsys.readouterr()
    _expire(db, apply=True)
    assert "applied: 0 finding(s)" in capsys.readouterr().out
    assert _snapshot(db) == after_first  # updated_at not re-stamped either


@pytest.fixture
def _cluster(tmp_path, monkeypatch):
    fc = FakeConcord()
    monkeypatch.setattr(cc, "_read_registry", lambda: list(LOCAL))
    monkeypatch.setattr(cc, "_self_session", lambda: (A, 0, "ansible-02"))
    monkeypatch.setattr(cc, "_git_info", lambda cwd: ("ansible", "main"))
    monkeypatch.setattr(cc, "_bus_cfg", lambda: (fc.url, {"Content-Type": "application/json"}))
    monkeypatch.setenv("HOME", str(tmp_path))
    yield fc
    fc.close()


def test_sync_pull_does_not_resurrect_an_expired_finding(tmp_path, _cluster):
    """The cluster ring still holds these findings as open. A later sync pulls with INSERT
    OR IGNORE (and skips same-author same-text copies under a server id), so the local
    expiry stands; and the push half never re-sends an old row."""
    old = cc._utc_ago(40 * _DAY)
    uid = "11111111-2222-4333-8444-555555555555"
    db = str(tmp_path / "c.db")
    conn = cc.init_concord(db)
    conn.execute("INSERT INTO findings (id, session_id, repo, summary, files, severity, status, "
                 "reviewer, created_at, updated_at, synced_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                 (uid, B, "ansible", "old open finding", "[]", "info", "open", "", old, old, old))
    conn.commit()
    conn.close()
    _expire(db, apply=True)
    expired = _rows(db)[uid]
    assert expired[:2] == ("stale", "auto-expire")
    _cluster.new_findings = [
        # same id, text that differs from the local copy: only INSERT OR IGNORE stops it
        {"id": uid, "session_id": B, "summary": "old open finding (cluster copy)",
         "severity": "info", "status": "open", "created_at": old, "updated_at": old},
        # same author and text under a server id: the same-text skip stops it
        {"id": "server-assigned-id", "session_id": B, "summary": "old open finding",
         "severity": "info", "status": "open", "created_at": old, "updated_at": old},
    ]
    cc._concord_sync(argparse.Namespace(db=db, quiet=True, timeout=4))
    assert _rows(db) == {uid: expired}
    assert _cluster.findings == []


# ── Codex: its index keeps the date a thread was named, not the date it last worked ──────

def test_codex_session_is_live_by_its_session_file(tmp_path):
    """The lead of a graph worked for days while the roster called it gone."""
    ids = {k: f"01a2baee-0000-7000-8000-00000000000{n}"
           for n, k in enumerate(("working", "stopped", "fresh", "no-file"))}
    now, named = time.time(), "2026-01-02T03:04:05.123456789Z"
    index = [{"id": i, "thread_name": k, "updated_at": named} for k, i in ids.items()]
    index[2]["updated_at"] = cc._utc_ago(60)          # just named, file older than that
    path = tmp_path / "session_index.jsonl"
    path.write_text("".join(json.dumps(r) + "\n" for r in index))
    day = tmp_path / "sessions" / "2026" / "01" / "02"  # the day it began, however long it runs
    day.mkdir(parents=True)
    for key, age in (("working", 60), ("stopped", 5 * 3600), ("fresh", 5 * 3600)):
        f = day / f"rollout-2026-01-02T03-04-05-{ids[key]}.jsonl"
        f.write_text("{}\n")
        os.utime(f, (now - age, now - age))
    unlisted = day / "rollout-2026-01-02T03-04-05-01a2baee-0000-7000-8000-00000000000f.jsonl"
    unlisted.write_text("{}\n")

    def live(name):
        rows = cc._declared_reader({"name": name, "shape": "jsonl", "path": str(path),
                                    "liveness": "none"})()
        assert [r["name"] for r in rows] == list(ids)  # the file adds no row of its own
        return {r["name"] for r in rows if cc._registry_live(r)}

    assert live("codex") == {"working", "fresh"}
    assert live("other") == {"fresh"}                  # another harness keeps its own date
