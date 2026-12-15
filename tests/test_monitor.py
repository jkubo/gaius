import json
import sys

import pytest

from gaius import _core, monitor, telemetry


@pytest.fixture
def local(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(telemetry, "_DB_PATH", tmp_path / "telemetry.db")
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    return monitor._path()


def test_monitor_no_side_effects_without_record(local, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["gaius", "monitor", "--json"])
    with pytest.raises(SystemExit) as rc:
        _core.main()
    assert rc.value.code == 0
    report = json.loads(capsys.readouterr().out)
    assert report["schema"] == "gaius.monitor.v1"
    assert report["canary"] and report["worker"]["state"] == "offline"
    assert report["code"]["files"] > 5
    assert report["domains"]["status"] == "facts_unavailable"
    assert not local.exists() and not _core.DB_PATH.exists() and not telemetry._DB_PATH.exists()
    assert monitor.cmd_monitor(["--latest"]) == 2


def test_private_history_upsert_retention_and_exit(local, monkeypatch, capsys):
    now = monitor.time.time()
    sample = monitor.collect([])
    monitor._save(local, dict(sample, ts=now - 36 * 86400))
    monitor._save(local, dict(sample, ts=now - 4 * 3600))
    assert monitor.cmd_monitor(["--record", "--managed", "--check", "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    codes = {a["code"] for a in report["alerts"]}
    assert {"rankd_unavailable", "hook_drift", "monitor_gap"} <= codes
    assert local.stat().st_mode & 0o077 == 0
    assert local.parent.stat().st_mode & 0o077 == 0
    assert monitor.cmd_monitor(["--latest", "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == report
    monitor._save(local, dict(report, marker=1))
    assert monitor.cmd_monitor(["--history", "2", "--json"]) == 0
    history = json.loads(capsys.readouterr().out)
    assert len(history) == 2 and history[-1]["marker"] == 1
    monkeypatch.setattr(monitor.time, "time", lambda: now + 4 * 3600)
    assert monitor.cmd_monitor(["--latest", "--check", "--json"]) == 1
    assert "stale" in capsys.readouterr().out


def test_source_metrics_and_regression(tmp_path):
    (tmp_path / "module.py").write_text("def work():\n" + "    pass\n" * 151)
    (tmp_path / "bad.py").write_text("def ?")
    code = monitor.code_metrics(tmp_path)
    assert code["long_functions"] == 1 and code["unreadable"] == 1
    assert code["largest"][0]["function"] == "work"
    assert code["revision"] == monitor.code_metrics(tmp_path)["revision"]
    code["long_functions"] = 16
    report = dict(ts=300, code=code, domains={}, canary=False)
    alerts = monitor._alerts(report, [dict(ts=1, code={"long_functions": 12})], False)
    assert {"source_unreadable", "growth_long_functions", "search_canary"} <= {a["code"] for a in alerts}


def test_notification_transition_hides_diagnostics(monkeypatch):
    calls = []
    monkeypatch.setattr(monitor.subprocess, "run", lambda cmd, **kw: calls.append(cmd))
    bad = {"alerts": [{"code": "hook_drift", "message": "private-canary", "severity": "warning"}]}
    monitor._notify(bad, {})
    monitor._notify(bad, bad)
    monitor._notify({}, bad)
    assert len(calls) == 2
    assert all("private-canary" not in str(c) for c in calls)


def test_refuse_public_or_linked_database(local, tmp_path):
    local.parent.mkdir(parents=True)
    public = tmp_path / "elsewhere"
    public.write_text("untouched")
    local.symlink_to(public)
    with pytest.raises(PermissionError):
        monitor._save(local, {"ts": 0})
    assert public.read_text() == "untouched"
    with pytest.raises(PermissionError):
        public.chmod(0o644)
        monitor._save(public, {"ts": 0})


def test_invalid_history_does_not_echo_data(local, capsys):
    local.parent.mkdir(parents=True)
    local.write_text("private-canary")
    assert monitor.cmd_monitor(["--latest"]) == 2
    response = capsys.readouterr()
    assert not response.out and "private-canary" not in response.err


def test_first_use_default_corpus_is_private(tmp_path, monkeypatch):
    import subprocess
    import os
    env = dict(os.environ, HOME=str(tmp_path), GAIUS_CONFIG="/dev/null")
    for key in ("GAIUS_DB_PATH", "PYTEST_CURRENT_TEST"):
        env.pop(key, None)
    # The normal test guard refuses to create the default path in this
    # process. Use a fresh, empty, test-owned home for first-install behavior.
    subprocess.run([sys.executable, "-B", "-c",
                    "import os; os.umask(0o022); import gaius; gaius.init_db().close()"],
                   env=env, check=True)
    assert (tmp_path / ".gaius/facts.db").stat().st_mode & 0o077 == 0


def test_linked_history_rejected_before_read_or_write(local, tmp_path):
    local.parent.mkdir(parents=True)
    local.touch(mode=0o600)
    (tmp_path / "alias").hardlink_to(local)
    with pytest.raises(PermissionError):
        monitor._history(local, 10)
    with pytest.raises(PermissionError):
        monitor._save(local, {"ts": 10})
    assert local.stat().st_size == 0
