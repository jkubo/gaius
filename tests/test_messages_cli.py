"""Exercise the two CLI entry points with a real, long-running mapped process."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


def test_review_example_is_local_and_explicitly_reads_the_reply(tmp_path):
    script = Path(__file__).resolve().parents[1] / "examples" / "messages" / "demo.py"
    result = subprocess.run(
        [sys.executable, "-IB", str(script)], cwd=tmp_path, capture_output=True,
        text=True, timeout=45, check=True,
        env={"PATH": os.defpath, "HOME": str(tmp_path), "GAIUS_CONCORD_BUS": "1",
             "GAIUS_DB_PATH": str(tmp_path / "untouched.db")},
    )
    assert "demo-author [read]" in result.stdout
    assert "demo-reviewer [unconfirmed]" in result.stdout
    assert result.stdout.rstrip().endswith("receipt becomes read")
    assert not list(tmp_path.iterdir())


@pytest.mark.skipif(not Path("/proc/self/comm").exists(), reason="Linux process registry")
def test_long_running_codex_can_receive_an_independent_reply(tmp_path):
    # Use named parent processes, so even a test run from another agent's
    # terminal has the same identity boundaries as the real hook clients.
    for name in ("codex", "claude"):
        shutil.copy("/bin/bash", tmp_path / name)
    sender = "4b941da0-0000-4000-8000-000000000001"
    reviewer = "beeab789-0000-4000-8000-000000000002"
    cfg = tmp_path / ".gaius"
    pid_dir = cfg / "concord-pids"
    pid_dir.mkdir(parents=True)
    (cfg / "config.yaml").write_text(
        "concord:\n  harnesses:\n  - name: codex\n    shape: jsonl\n"
        "    path: ~/index.jsonl\n    liveness: none\n")
    (tmp_path / "index.jsonl").write_text(json.dumps({
        "id": sender, "thread_name": "author", "updated_at": "2020-01-01T00:00:00Z"}))
    sessions = tmp_path / ".claude" / "sessions"
    sessions.mkdir(parents=True)
    (sessions / f"{os.getpid()}.json").write_text(json.dumps({
        "pid": os.getpid(), "sessionId": reviewer, "name": "reviewer", "status": "idle"}))
    env = {"HOME": str(tmp_path), "PATH": os.defpath, "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
           "GAIUS_CONCORD_BUS": "0", "CLAUDE_CODE_SESSION_ID": reviewer}

    def run(*args):
        p = subprocess.run([tmp_path / "claude", "-c", '"$@"; exit $?', "test",
                            sys.executable, "-B", "-m", "gaius", "messages", *args],
                           cwd=tmp_path, env=env, capture_output=True, text=True, timeout=20)
        assert p.returncode == 0, p.stderr
        return json.loads(p.stdout)

    # Hold the mapped process open while the reviewer replies. The inherited
    # Claude env must never become the Codex sender identity.
    with subprocess.Popen([tmp_path / "codex", "-c",
                           'echo "$1" > ".gaius/concord-pids/$$"; '
                           '"$2" -B -m gaius messages send reviewer "brief" --json || exit 1; '
                           '"$2" -B -m gaius messages wait --timeout 15 --json || exit 1; '
                           'read -r -t 30 proceed && "$2" -B -m gaius messages read; exit $?',
                           "test", sender, sys.executable], cwd=tmp_path, env=env, text=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as author:
        try:
            request = json.loads(author.stdout.readline())
            assert request["from_sid"] == sender
            assert request["to_sid"] == reviewer
            assert request["bus"] == "local only"
            answer = run("reply", request["id"][:8], "findings", "--json")
            assert answer["to_sid"] == sender
            assert answer["from_sid"] == reviewer
            notice = json.loads(author.stdout.readline())
            assert notice == {"status": "unread", "id": answer["id"]}
            before = run("thread", answer["id"], "--json")
            assert [m["body"] for m in before] == ["brief", "findings"]
            assert before[-1]["state"] == "unconfirmed"
            out, err = author.communicate("go\n", timeout=20)
            assert author.returncode == 0 and "findings" in out, err
        finally:
            if author.poll() is None:
                author.kill()
    assert run("thread", request["id"], "--json")[-1]["state"] == "read"
    assert sender not in [r["session_id"] for r in run("sessions", "--json") if r["live"]]
    assert not (cfg / "facts.db").exists()
