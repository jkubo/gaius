"""The two telemetry writers share one privacy contract, including upgrades."""

import os
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from gaius import hook_observer, telemetry


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    path = tmp_path / "events" / "telemetry.db"
    monkeypatch.setenv("GAIUS_TELEMETRY_DB", str(path))
    monkeypatch.setattr(telemetry, "_DB_PATH", path)
    monkeypatch.setattr(telemetry, "_conn", None)
    yield path
    if telemetry._conn is not None:
        telemetry._conn.close()


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def _standalone_hook(db_path):
    # Simulate the installed copy with no Gaius imports or site packages.
    script = """
import runpy, sys
observer = runpy.run_path(sys.argv[1])
attempt = observer['begin']('SessionStart', 'test', 'synthetic')
assert attempt
observer['finish'](attempt, 'ok', 0)
"""
    subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", script, hook_observer.__file__],
        env={"HOME": str(db_path.parent.parent), "GAIUS_TELEMETRY_DB": str(db_path)},
        check=True, timeout=10, umask=0o022,
    )


@pytest.mark.parametrize("hook_first", [True, False])
def test_private_creation_from_either_writer(db_path, hook_first):
    if hook_first:
        _standalone_hook(db_path)
        assert _mode(db_path) == 0o600
    previous = os.umask(0o022)
    try:
        db = telemetry._get_conn()
    finally:
        os.umask(previous)
    assert _mode(db_path.parent) == 0o700
    for suffix in ("", "-wal", "-shm"):
        assert _mode(Path(str(db_path) + suffix)) == 0o600
    if not hook_first:
        _standalone_hook(db_path)
    assert db.execute("SELECT status FROM hook_deliveries").fetchone()[0] == "ok"


@pytest.mark.parametrize("writer", ["hook", "cli"])
def test_upgrade_keeps_existing_data_and_directory_modes(db_path, writer):
    db_path.parent.mkdir()
    db_path.parent.chmod(0o755)
    unrelated = db_path.parent / "other.db"
    unrelated.touch()
    unrelated.chmod(0o644)
    with closing(sqlite3.connect(db_path)) as db:
        db.execute("CREATE TABLE marker AS SELECT 42 AS value")
        db.commit()
    db_path.chmod(0o644)
    if writer == "hook":
        _standalone_hook(db_path)
    else:
        telemetry._get_conn()
    assert _mode(db_path) == 0o600
    assert _mode(db_path.parent) == 0o755
    assert _mode(unrelated) == 0o644
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT value FROM marker").fetchone()[0] == 42


def test_existing_sidecar_modes_repaired_without_creating_or_truncating(db_path):
    hook_observer.prepare_telemetry_db(db_path)
    assert list(db_path.parent.iterdir()) == [db_path]
    sidecars = [Path(str(db_path) + suffix) for suffix in ("-wal", "-shm", "-journal")]
    for path in sidecars:
        path.write_bytes(b"old data")
        path.chmod(0o644)
    hook_observer.prepare_telemetry_db(db_path)
    for path in sidecars:
        assert _mode(path) == 0o600
        assert path.read_bytes() == b"old data"


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
@pytest.mark.parametrize("link", [os.symlink, os.link])
def test_writers_refuse_linked_files_and_leave_target_untouched(db_path, suffix, link):
    db_path.parent.mkdir()
    other = db_path.parent / "other"
    other.write_bytes(b"unrelated")
    other.chmod(0o644)
    link(other, str(db_path) + suffix)
    with pytest.raises(PermissionError):
        telemetry._get_conn()
    assert hook_observer.begin("SessionStart", "test") == ""
    assert _mode(other) == 0o644
    assert other.read_bytes() == b"unrelated"


def test_linked_parent_is_left_alone(db_path):
    other = db_path.parent.parent / "other"
    other.mkdir()
    other.chmod(0o755)
    db_path.parent.symlink_to(other, target_is_directory=True)
    with pytest.raises(OSError):
        telemetry._get_conn()
    assert hook_observer.begin("SessionStart", "test") == ""
    assert _mode(other) == 0o755
    assert list(other.iterdir()) == []


def test_ownership_mismatch_skips_telemetry_without_chmod(db_path, monkeypatch):
    db_path.parent.mkdir()
    db_path.touch()
    db_path.chmod(0o644)
    other_uid = db_path.stat().st_uid + 1
    monkeypatch.setattr(os, "geteuid", lambda: other_uid)
    with pytest.raises(PermissionError):
        telemetry._get_conn()
    assert hook_observer.begin("SessionStart", "test") == ""
    assert _mode(db_path) == 0o644
    assert db_path.stat().st_size == 0
