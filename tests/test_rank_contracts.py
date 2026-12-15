"""Worker failure, freshness and diagnostic contracts with synthetic local data."""
import json
import os
import socket
import struct
import tempfile
import time
from contextlib import closing
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from gaius import hook_observer, landscape, rankd, snapshot, telemetry, traces
from tests.test_rankd import corpus, opts  # noqa: F401 - shared pytest fixtures
from tests.test_traces import inject, isolated  # noqa: F401 - shared pytest fixture


def _request(opts):
    return dict(code=rankd._code(), database=rankd._database(), vector=None,
                options=dict(opts, seen=[]), expires=time.monotonic() + 60)


@pytest.mark.skipif(os.name != "posix", reason="Unix rank worker")
def test_server_recovers_from_failed_build_and_bad_frame(corpus, opts, monkeypatch, capsys):
    # A binary metadata field makes the entire snapshot uncacheable.
    corpus.execute("UPDATE facts SET provenance=?", (b"private-metadata",))
    corpus.commit()
    request = _request(opts)
    replies = []

    def clients():
        for frame in ({"status": True}, request, b"private-malformed-request\n",
                      dict(request, expires=0), request, {"status": True}):
            reader, writer = socket.socketpair()
            with reader, writer:
                reader.settimeout(1)
                reader.sendall(frame if isinstance(frame, bytes) else rankd._encode(frame))
                yield writer, None
                data = reader.recv(rankd._MAX_BYTES + 1)
                replies.append(json.loads(data) if data else None)
            if len(replies) == 2:
                corpus.execute("UPDATE facts SET provenance=NULL")
                corpus.commit()
        raise TimeoutError

    # Drive the actual loop on this thread without sleeps or a background worker.
    connections = clients()
    monkeypatch.setattr(socket.socket, "accept", lambda server: next(connections))
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        monkeypatch.setenv("HOME", home)
        path = rankd._path()
        path.parent.mkdir(parents=True, mode=0o700)
        with socket.socket(socket.AF_UNIX) as abandoned:
            abandoned.bind(str(path))
            path.chmod(0o600)
        assert rankd.cmd_rankd(["serve"]) == 0
        assert not path.exists()
    assert replies[:4] == [{"state": "unavailable", "entries": 0, "hits": 0, "loads": 0},
                           {"state": "stale"}, None, None]
    assert replies[4]["state"] == "warm"
    assert [row["id"] for row in replies[4]["rows"]] == [1]
    assert replies[5] == {"state": "warm", "entries": 1, "hits": 1, "loads": 1}
    output = capsys.readouterr()
    assert "private" not in json.dumps(replies) + output.out + output.err


@pytest.mark.skipif(os.name != "posix", reason="Unix rank worker")
def test_idle_expiry_after_build_leaves_replacement_path_alone(corpus, monkeypatch):
    warm = snapshot.CorpusCache.warm
    with tempfile.TemporaryDirectory(dir="/tmp") as home:
        monkeypatch.setenv("HOME", home)
        path = rankd._path()

        def slow_build(cache):
            snap = warm(cache)
            path.rename(path.with_suffix(".old"))
            path.write_text("replacement")
            return snap

        monkeypatch.setattr(snapshot.CorpusCache, "warm", slow_build)
        monkeypatch.setattr(rankd, "time", SimpleNamespace(monotonic=Mock(side_effect=[10, 12])))
        monkeypatch.setattr(socket.socket, "accept", lambda server: pytest.fail("idle deadline passed"))
        rankd._serve(1)
        assert path.read_text() == "replacement"


def test_commit_after_scoring_discards_whole_reply(corpus, opts, monkeypatch):
    request = _request(opts)
    original = landscape._rank_facts

    def reject_after_ranking(*args, **kwargs):
        selected, counts = original(*args, **kwargs)
        assert len(selected) == 1
        corpus.execute("UPDATE facts SET review_state='rejected'")
        corpus.commit()
        return selected, counts

    with closing(snapshot.CorpusCache()) as cache:
        first = cache.warm()
        assert rankd._rank(dict(request, database=[]), cache, first, request["code"]) == {
            "state": "incompatible"}
        monkeypatch.setattr(landscape, "_rank_facts", reject_after_ranking)
        assert rankd._rank(request, cache, first, request["code"]) == {"state": "stale"}
        assert not cache.valid(first)
        assert not cache.get().entries


def test_semantic_request_and_incomplete_query_handling(corpus, opts):
    request = _request(opts)
    vector = [1.0] + [0.0] * (landscape._EMBED_DIM - 1)
    request["vector"] = vector
    assert rankd._validate(request) == (opts, vector)
    for malformed in (vector[:-1], [True, *vector[1:]], [1.1, *vector[1:]], [float("nan"), *vector[1:]]):
        with pytest.raises(ValueError, match="invalid options"):
            rankd._validate(dict(request, vector=malformed))
    with closing(snapshot.CorpusCache()) as cache:
        snap = cache.warm()
        assert snap.similarities(None) == snap.similarities(vector[:-1]) == {}
        reply = rankd._rank(request, cache, snap, request["code"])
        assert reply["state"] == "warm"
        assert [r["id"] for r in reply["rows"]] == [1]
        assert reply["rows"][0]["signals"]["cosine"] is None


@pytest.mark.parametrize(("response", "reason"), [
    (None, None),
    ({"state": "unavailable"}, "unavailable"),
    ({"state": "stale"}, "stale"),
    ({"state": "private-status"}, "worker_error"),
    ({"state": "warm", "rows": [], "screened": 0, "counts": {"private-count": 1}}, "worker_error"),
    ({"state": "warm", "rows": [], "screened": True, "counts": {}}, "worker_error"),
    ({"state": "warm", "rows": [{"id": 1}, {"id": 1}], "screened": 0, "counts": {}}, "worker_error"),
])
def test_fallback_reranks_locally_and_retains_only_reason(corpus, opts, tmp_path, monkeypatch,
                                                         response, reason):
    monkeypatch.setattr(rankd, "_path", lambda: tmp_path if response else tmp_path / "absent")
    worker = Mock(return_value=response)
    monkeypatch.setattr(rankd, "_request", worker)
    parsed = SimpleNamespace(task=opts["task"], domain=None, fact_policy="standard",
                             corpus_limit=8, no_rank_cache=False)
    rows, audit = landscape._retrieve_facts(parsed, None, set(), 1200, False)
    assert worker.call_count == int(response is not None)
    assert [row["entry"]["fact_id"] for row in rows] == [1]
    assert audit["path"] == "direct" and audit.get("fallback") == reason
    assert "private" not in json.dumps(audit)


def test_frame_boundary_expiry_and_incomplete_input(monkeypatch):
    monkeypatch.setattr(rankd, "_MAX_BYTES", 7)
    sock = Mock()
    sock.recv.side_effect = [b'{"n":', b'1}', b"\n"]
    assert rankd._read(sock, time.monotonic() + 1) == {"n": 1}
    for chunks in ([b'{"n":1}', b""], [b"[]\n"], [b'{"n":12}\n']):
        sock.recv.side_effect = chunks
        with pytest.raises(ValueError, match="bad rank message"):
            rankd._read(sock, time.monotonic() + 1)
    sock.reset_mock()
    with pytest.raises(TimeoutError):
        rankd._read(sock, time.monotonic() - 1)
    sock.recv.assert_not_called()


@pytest.mark.skipif(os.name != "posix", reason="Unix peer credentials")
def test_peer_checks_when_supported(monkeypatch):
    peer = Mock()
    monkeypatch.setattr(socket, "SO_PEERCRED", 17, raising=False)
    peer.getsockopt.return_value = struct.pack("3i", 0, os.getuid() + 1, 0)
    with pytest.raises(PermissionError, match="unexpected peer"):
        rankd._peer(peer)
    monkeypatch.delattr(socket, "SO_PEERCRED")
    rankd._peer(peer)
    peer.getsockopt.assert_called_once()


def test_cli_status_and_startup_errors_do_not_print_exception_details(monkeypatch, capsys):
    status = Mock(side_effect=[{"state": "warm", "hits": 2}, OSError("private-path")])
    monkeypatch.setattr(rankd, "_request", status)
    assert rankd.cmd_rankd(["status"]) == 0
    assert "hits=2" in capsys.readouterr().out
    assert rankd.cmd_rankd(["status", "--json"]) == 1
    assert json.loads(capsys.readouterr().out) == {"state": "offline"}
    start = Mock(side_effect=[OSError("private-path"), KeyboardInterrupt])
    monkeypatch.setattr(rankd, "_serve", start)
    with pytest.raises(SystemExit) as error:
        rankd.cmd_rankd(["serve", "--idle-seconds", "0"])
    assert error.value.code == 2
    start.assert_not_called()
    assert rankd.cmd_rankd(["serve"]) == 1
    assert rankd.cmd_rankd(["serve"]) == 0
    output = capsys.readouterr()
    assert "Cannot start" in output.err
    assert "private-path" not in output.err + output.out


@pytest.mark.parametrize("linked", [False, True])
def test_stored_trace_and_text_explanation_omit_private_fields(isolated, monkeypatch, capsys, linked):
    monkeypatch.delenv("GAIUS_DELIVERY_ID", raising=False)
    if linked:
        attempt = hook_observer.begin("UserPromptSubmit", "codex", "private-session")
        monkeypatch.setenv("GAIUS_DELIVERY_ID", attempt)
    inject()
    capsys.readouterr()
    if linked:
        hook_observer.finish(attempt, "ok", 0, 10, 5, "private-output", True)
    event, report = telemetry._get_conn().execute(
        "SELECT prompt_event_id, report FROM retrieval_traces").fetchone()
    assert len(json.loads(report)["selected"]) == 4
    assert traces.cmd_explain(["--event-id", str(event)]) == 0
    text = capsys.readouterr().out
    assert "direct" in text and "tfidf=" in text and "review=confirmed" in text
    assert ("Hook codex ok" if linked else "No linked hook delivery.") in text
    for value in ("widget", "prompt-canary", "private-", "first-session", "line-", "author"):
        assert value not in report + text


def test_failed_trace_writes_preserve_original_and_corruption_is_quiet(isolated, capsys):
    inject()
    capsys.readouterr()
    original = traces.read_trace(isolated)
    event = original["prompt_event_id"]
    traces.record_trace(event, {"path": "duplicate"}, [])
    traces.record_trace(event + 1, {"elapsed_ms": float("nan")}, [])
    db = telemetry._get_conn()
    assert db.execute("SELECT COUNT(*) FROM retrieval_traces").fetchone()[0] == 1
    assert traces.read_trace(isolated) == original
    with db:
        db.execute("UPDATE retrieval_traces SET report='private-malformed-report'")
    assert traces.cmd_explain([]) == 1
    result = capsys.readouterr()
    assert result.out.strip() == "No matching local trace available."
    assert not result.err


@pytest.mark.parametrize("report", [None, [], "private-report"])
def test_non_object_report_is_unavailable_in_both_formats(isolated, capsys, report):
    inject()
    capsys.readouterr()
    with telemetry._get_conn() as db:
        db.execute("UPDATE retrieval_traces SET report=?", (json.dumps(report),))
    assert traces.cmd_explain([]) == 1
    assert traces.cmd_explain(["--json"]) == 1
    result = capsys.readouterr()
    assert result.out.splitlines() == ["No matching local trace available.", "null"]
    assert not result.err


def test_short_report_is_still_available_as_json(isolated, capsys):
    inject()
    capsys.readouterr()
    short = {"counts": {"pool": 1}, "selected": []}
    with telemetry._get_conn() as db:
        db.execute("UPDATE retrieval_traces SET report=?", (json.dumps(short),))
    assert traces.cmd_explain([]) == 1
    assert capsys.readouterr().out.strip() == "No matching local trace available."
    assert traces.cmd_explain(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["corpus"] == short


@pytest.mark.parametrize("field", ["counts", "selected", "signals", "score", "evidence", "id", "tokens", "priority", "cosine"])
def test_bad_collection_or_late_row_never_prints_partial_explanation(isolated, capsys, field):
    inject()
    capsys.readouterr()
    report = traces.read_trace(isolated)["corpus"]
    assert len(report["selected"]) > 1
    if field in ("counts", "selected"):
        report[field] = [] if field == "counts" else {}
    elif field == "cosine":
        report["selected"][-1]["signals"]["cosine"] = float("inf")
    else:
        invalid = {"id": [], "tokens": {}, "priority": float("nan")}
        report["selected"][-1][field] = invalid.get(field, "private-invalid-value")
    with telemetry._get_conn() as db:
        db.execute("UPDATE retrieval_traces SET report=?", (json.dumps(report),))
    assert traces.cmd_explain([]) == 1
    result = capsys.readouterr()
    assert result.out.strip() == "No matching local trace available."
    assert not result.err
