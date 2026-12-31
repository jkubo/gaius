"""Parity, privacy and fallback for the opt-in worker, including real socket traffic."""
import json
import math
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path

import pytest

from gaius import _core, facts, landscape, rankd
from gaius.snapshot import CorpusCache

pytestmark = pytest.mark.skipif(not hasattr(socket, "AF_UNIX") or os.name != "posix",
                                reason="POSIX Unix socket tests")


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    path = tmp_path / "facts.db"
    monkeypatch.setattr(_core, "DB_PATH", path)
    monkeypatch.setattr(landscape, "MEMORY_DIR", None)
    monkeypatch.setenv("GAIUS_HANDOFF_DIR", str(tmp_path / "absent"))
    monkeypatch.setenv("GAIUS_DB_PATH", str(path))
    monkeypatch.setenv("GAIUS_CONFIG", os.devnull)
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1]))
    monkeypatch.delenv("GAIUS_RANK_CACHE", raising=False)
    with closing(facts.init_db()) as conn:
        conn.execute("""INSERT INTO facts
            (id, domain, fact_key, fact_text, fact_type, first_seen, review_state)
            VALUES (1,'ops','private-key-name','widget internal-only','incident',
                    datetime('now'), 'confirmed')""")
        conn.commit()
        yield conn


@pytest.fixture
def opts():
    return dict(task="widget widget widget", seen=set(), policy="standard", limit=8, budget=1200, cap=None)


@pytest.fixture
def worker(corpus, monkeypatch):
    # Typical pytest workdirs can overflow the Unix address limit.
    with tempfile.TemporaryDirectory(prefix="rank-", dir="/tmp") as home:
        monkeypatch.setenv("HOME", home)
        p = subprocess.Popen([sys.executable, "-B", "-m", "gaius", "rankd", "serve",
                              "--idle-seconds", "30"], cwd=home, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE)
        try:
            for _ in range(150):
                if p.poll() is not None:
                    pytest.fail("rank worker failed to start")
                if rankd._path().exists():
                    try:
                        if rankd._request({"status": True})["state"] == "warm":
                            break
                    except OSError:
                        pass
                time.sleep(.03)
            else:
                pytest.fail("worker did not become ready")
            yield p
        finally:
            p.terminate()
            p.communicate(timeout=5)


@pytest.mark.parametrize("name,expected", [("codex", []), ("claude", [])])
def test_client_policy_round_trip(corpus, worker, opts, name, expected):
    opts.update(context_policy=name, task="widget widget widget failure", limit=2, policy="uncontested")
    direct, counts = landscape._rank_facts(landscape._corpus_entries(corpus, None, None), {}, **opts)
    audit = {}
    warm = rankd.cached_rank(corpus, None, opts, audit)
    assert audit["path"] == "warm" and audit["counts"] == counts
    assert [r["strength"] for r in warm] == [r["strength"] for r in direct] == expected
    assert [r["entry"]["fact_id"] for r in warm] == [r["entry"]["fact_id"] for r in direct]


@pytest.mark.parametrize("name", ["codex", "claude"])
def test_scoped_controls_through_live_worker(corpus, request, opts, name):
    def insert(i, scope, control, version):
        text = f"queue limit site={scope} env=prod service=images control={control} revision={version}"
        corpus.execute("""INSERT INTO facts
            (id,domain,fact_key,fact_text,fact_type,first_seen,review_state)
            VALUES (?,'ops',?,?,'incident',datetime('now'),'confirmed')""", (i, str(i), text))
    insert(2, "north", "cpu", 1)
    insert(3, "north", "cpu", 4)
    insert(4, "north", "io", 2)
    insert(5, "south", "network", 1)
    insert(6, "north", "network", 1)
    corpus.commit()
    request.getfixturevalue("worker")  # Load after the corpus, not a stale snapshot.
    opts.update(context_policy=name, task="queue limit site=north env=prod service=images controls=cpu,io,network",
                limit=3, policy="uncontested", budget=1200)
    for limit, expected in [(3, {3, 4, 6}), (2, set())]:
        opts["limit"] = limit
        direct, counts = landscape._rank_facts(landscape._corpus_entries(corpus, None, None), {}, **opts)
        audit = {}
        warm = rankd.cached_rank(corpus, None, opts, audit)
        assert audit["path"] == "warm" and counts == audit["counts"]
        assert counts.get("older_revision") == 1, list(counts.items())
        assert [r["text"] for r in warm] == [r["text"] for r in direct]
        assert {r["entry"]["fact_id"] for r in direct} == expected


def test_increasing_priority_in_client_reply_falls_back(corpus, opts, monkeypatch):
    corpus.execute("""INSERT INTO facts
        (id,domain,fact_key,fact_text,fact_type,first_seen,review_state)
        VALUES (2,'ops','example','widget longer observation','incident',datetime('now'),'confirmed')""")
    corpus.commit()
    opts.update(task="widget " * 8, context_policy="codex", limit=2, policy="uncontested")
    ranked, counts = landscape._rank_facts(landscape._corpus_entries(corpus, None, None), {}, **opts)
    assert len(ranked) == 2 and ranked[0]["priority"] > ranked[1]["priority"]
    rows = [dict(id=r["entry"]["fact_id"], signals=r["signals"], tokens=r["tokens"],
                 score=r["score"], priority=r["priority"]) for r in ranked]
    reply = dict(state="warm", rows=rows, counts=counts, screened=0)
    monkeypatch.setattr(rankd, "_path", lambda: _core.DB_PATH)
    monkeypatch.setattr(rankd, "_request", lambda request: reply)
    assert len(rankd.cached_rank(corpus, None, opts, {})) == 2
    rows.reverse()
    audit = {}
    assert rankd.cached_rank(corpus, None, opts, audit) is None
    assert audit["fallback"] == "worker_error"


def test_round_trip_private_socket_alias_recheck_and_stale_row(corpus, worker, opts, monkeypatch):
    assert rankd._path().stat().st_mode & 0o777 == 0o600
    assert rankd._path().parent.stat().st_mode & 0o777 == 0o700
    assert rankd._request({"status": True})["entries"] == 1
    request = rankd._request
    replies = []

    def capture(data):
        reply = request(data)
        replies.append(reply)
        return reply

    monkeypatch.setattr(rankd, "_request", capture)
    audit = {}
    result = rankd.cached_rank(corpus, None, opts, audit)
    assert result and audit["path"] == "warm"
    assert result[0]["entry"]["fact_id"] == 1
    assert "internal-only" in result[0]["text"]
    assert "private-key-name" not in json.dumps(replies)
    assert "internal-only" not in json.dumps(replies)
    assert "widget" not in json.dumps(replies)
    original = replies[0]
    for field in ("cosine", "priority"):
        corrupt = json.loads(json.dumps(original))
        row = corrupt["rows"][0]
        if field == "cosine":
            row["signals"]["cosine"] = 0
        else:
            row["priority"] += 1
        with pytest.raises(ValueError):
            rankd._restore(corpus, corrupt, opts)
    key = landscape._corpus_key(result[0]["text"])
    assert rankd.cached_rank(corpus, None, dict(opts, seen={key}), audit) == []
    assert audit["counts"]["session_dedup"] == 1
    assert rankd.cached_rank(corpus, None, dict(opts, policy="checked"), {}) == []
    with monkeypatch.context() as m:
        m.setattr(rankd, "_code", lambda: "incompatible")
        assert rankd.cached_rank(corpus, None, opts, audit) is None
        assert audit["fallback"] == "incompatible"
    corpus.execute("UPDATE facts SET review_state='rejected'")
    corpus.commit()
    # The worker reloads after each reply, so it may have seen this change already.
    # If not, it says so once and is current for the next request.
    audit = {}
    result = rankd.cached_rank(corpus, None, opts, audit)
    if result is None:
        assert audit["fallback"] == "stale"
        result = rankd.cached_rank(corpus, None, opts, {})
    assert result == []
    # Even an old valid-looking reply cannot reintroduce a rejected fact.
    monkeypatch.setattr(rankd, "_request", lambda data: replies[0])
    assert rankd.cached_rank(corpus, None, opts, {}) is None


def test_worker_leaves_when_its_own_source_changes(corpus, monkeypatch):
    """Without this, one merge to an editable install puts every prompt on the slow path."""
    with tempfile.TemporaryDirectory(prefix="rank-", dir="/tmp") as home:
        monkeypatch.setenv("HOME", home)
        monkeypatch.setenv("PYTHONPATH", home)
        source = Path(home) / "gaius"
        shutil.copytree(Path(rankd.__file__).parent, source, ignore=shutil.ignore_patterns("__pycache__"))
        p = subprocess.Popen([sys.executable, "-B", "-m", "gaius", "rankd", "serve", "--idle-seconds", "30"],
                             cwd=home, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

        def ask():
            for _ in range(150):
                try:
                    return rankd._request({"status": True})["state"]
                except OSError:
                    time.sleep(.03)
            pytest.fail("worker did not answer")

        try:
            assert ask() == ask() == "warm" and p.poll() is None
            with (source / "scoring.py").open("a") as f:
                f.write("# merged while the worker was running\n")
            assert ask() == "warm"
            assert p.wait(timeout=5) == 0
            assert not rankd._path().exists()
        finally:
            p.kill()
            p.communicate(timeout=5)


def test_change_since_the_last_reload_falls_back(corpus, opts, tmp_path, monkeypatch):
    """Serve from this process, so that no reload can slip in before the request."""
    with closing(CorpusCache()) as cache:
        snap = cache.warm()

        def serve(message):
            left, right = socket.socketpair()
            with left, right:
                left.sendall(rankd._encode(message))
                rankd._handle(right, cache, snap, rankd._code(), 0, 1)
                return rankd._read(left, time.monotonic() + 1)

        monkeypatch.setattr(rankd, "_path", lambda: tmp_path)
        monkeypatch.setattr(rankd, "_request", serve)
        assert len(rankd.cached_rank(corpus, None, opts, {})) == 1
        corpus.execute("UPDATE facts SET review_state='rejected'")
        corpus.commit()
        audit = {}
        assert rankd.cached_rank(corpus, None, opts, audit) is None
        assert audit["fallback"] == "stale"


def test_refresh_during_request_even_with_zero_hits(corpus, opts, worker, monkeypatch):
    request = rankd._request

    def concurrent_write(data):
        response = request(data)
        with closing(sqlite3.connect(str(_core.DB_PATH))) as writer:
            writer.execute("UPDATE facts SET fact_text='replacement'")
            writer.commit()
        return response

    monkeypatch.setattr(rankd, "_request", concurrent_write)
    audit = {}
    assert rankd.cached_rank(corpus, None, dict(opts, policy="checked"), audit) is None
    assert audit["fallback"] == "changed"


def test_directory_must_be_private_and_no_regular_file_clobber(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    path = rankd._path()
    path.parent.mkdir(parents=True)
    path.parent.chmod(0o755)
    with pytest.raises(PermissionError):
        rankd._request({"status": True})
    path.parent.chmod(0o700)
    path.write_text("leave me alone")
    with pytest.raises(PermissionError):
        rankd._serve(1)
    assert path.read_text() == "leave me alone"


@pytest.mark.parametrize("patch", [{"seen": ["raw query"]}, {"limit": True}, {"limit": 0},
                                    {"cap": math.inf}, {"policy": "bogus"}, {"task": "a" * 4097},
                                    {"file": "unexpected"}, {"budget": -1}])
def test_bad_requests_are_refused(opts, patch):
    with pytest.raises(ValueError):
        rankd._validate(dict(vector=None, options={**opts, "seen": [], **patch}))


def test_failures_use_direct_route(corpus, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(rankd, "_path", lambda: tmp_path)
    monkeypatch.setattr(rankd, "_request", lambda msg: {"state": "warm", "rows": [{}]})
    landscape.cmd_inject(["--budget", "1200", "--task", "widget widget widget", "--no-semantic", "--no-always-skills"])
    assert "internal-only" in capsys.readouterr().out


def test_request_bounds_and_no_hanging_read():
    with pytest.raises(ValueError):
        rankd._encode({"oversize": "x" * rankd._MAX_BYTES})
    left, right = socket.socketpair()
    with left, right, pytest.raises(TimeoutError):
        rankd._read(left, time.monotonic() + 0.02)
