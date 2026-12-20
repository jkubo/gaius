"""Exercise the command through real Git commits and a disposable facts database."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys

import pytest

from gaius import _core
from gaius.change_review import changes, config, memory
from gaius.change_review.practice import (
    _challenge, _item, record_decision, record_recall, report,
)


def manifest(value, name="orchid"):
    return f"""apiVersion: garden.example/v1
kind: Archive
metadata: {{namespace: green, name: {name}}}
spec:
  backup:
    retentionPolicy: "{value}"
"""


def commit(root, files, days=0):
    env = dict(PATH=os.environ["PATH"], HOME=str(root.parent), GIT_CONFIG_NOSYSTEM="1",
               GIT_CONFIG_GLOBAL=os.devnull)
    env["GIT_COMMITTER_DATE"] = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    def git(*args):
        subprocess.run(["git", "-c", "user.email=example@example.invalid", "-c", "user.name=Example",
                        *args], cwd=root, env=env, capture_output=True, check=True)
    if not (root / ".git").exists():
        git("init", "-q")
    for file, text in files.items():
        path = root / file
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_text(text)
    git("add", ".")
    git("commit", "-q", "-m", "synthetic fixture")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(_core, "DB_PATH", tmp_path / "facts.db")
    monkeypatch.setattr(_core, "init_db", lambda: pytest.fail("Exercise migrated the corpus"))
    for days, value in [(10, "21d"), (0, "6d")]:
        commit(root, {"orchid/cluster.yaml": manifest(value)}, days)
    (root / "orchid/cluster.yaml").write_text(manifest("100d"))
    return root


@pytest.fixture
def cli(repo, capsys, monkeypatch):
    def run(*args, answers=(), error=False):
        responses = iter(answers)
        monkeypatch.setattr("builtins.input", lambda prompt: next(responses))
        monkeypatch.setattr(sys, "argv", ["gaius", *args, "--repo", str(repo)])
        if error:
            with pytest.raises(SystemExit, match="2"):
                _core.main()
            return capsys.readouterr().err
        _core.main()
        output = capsys.readouterr().out
        return json.loads(output) if "--json" in args else output
    return run


def insert(*facts):
    with closing(sqlite3.connect(_core.DB_PATH)) as conn, conn:
        conn.execute("""CREATE TABLE facts (
            id INTEGER PRIMARY KEY, fact_text, domain DEFAULT 'garden', fact_key DEFAULT 'key',
            first_seen DEFAULT '2024-01-01', review_state DEFAULT 'auto', tombstoned_at,
            outcome, conflict_with, last_verification_result, last_verified_at, training_excluded)""")
        conn.executemany("INSERT INTO facts(fact_text) VALUES (?)", [(note,) for note in facts])


OLD = "Orchid backup retention is 21 days."
NEW = "Orchid backup retention is 6 days."


def test_scan_preserves_evidence_without_a_current_note(cli):
    insert(*(["Orchid restore health checks are green"] * 70), OLD + " Never reproduce this sentence.")
    db = _core.DB_PATH
    before = db.read_bytes()
    data = cli("changes", "--json", "--since", "3d")
    assert data["files"] == {"compared": 1, "skipped": 0, "unsupported": 0}
    assert data["memory"] == "available"
    item, = data["items"]
    assert (item["previous"], item["committed"]) == ("21d", "6d")
    assert item["field"] == "spec.backup.retentionPolicy"
    assert item["observed"] == {"status": "not_supplied"}
    assert item["mentions"] == [{"id": 71, "mentions": "previous", "review": "auto",
                                 "verification": "unverified", "first_seen": "2024-01-01",
                                 "conflict": False, "inferred": False}]
    assert item["review_candidate"]
    assert "reproduce" not in json.dumps(data) + cli("changes", "--review")
    assert db.read_bytes() == before
    assert not (Path.home() / ".gaius").exists()


def test_nearby_mentions_and_ambiguous_rows(cli):
    insert(OLD, NEW, OLD + " " + NEW, "Otter backup retention is 21d.",
           "Orchid backup succeeded. Other log retention 21 days.",
           "Orchid backup retention 6d; unrelated trace deletion after 21 days.",
           "Orchid backup retention 121d", "Orchid backup retention is 504h.",
           "Orchid backup retention 21-day, now 12 days.",
           "Orchid backup retention 0.21d", "Orchid backup retention 21 dollars.")
    rows = cli("changes", "--json")["items"][0]["mentions"]
    assert [(r["id"], r["mentions"]) for r in rows] == [
        (1, "previous"), (2, "committed"), (3, "mixed"), (6, "committed"),
        (8, "previous"), (9, "mixed")]
    with closing(sqlite3.connect(_core.DB_PATH)) as conn, conn:
        conn.execute("DELETE FROM facts WHERE id IN (1, 8)")
    assert cli("changes", "--review", "--json")["items"] == []


def test_screens_lifecycle_credentials_and_untrusted_fields(cli):
    insert(*([OLD] * 10))
    material = "xai-" + "A" * 24
    with closing(sqlite3.connect(_core.DB_PATH)) as conn, conn:
        conn.executescript("""
          UPDATE facts SET outcome='rejected' WHERE id=1;
          UPDATE facts SET review_state='rejected' WHERE id=2;
          UPDATE facts SET tombstoned_at='today' WHERE id=3;
          UPDATE facts SET training_excluded=1 WHERE id=4;
          UPDATE facts SET domain=NULL WHERE id=5;
          UPDATE facts SET fact_text=42 WHERE id=6;
          UPDATE facts SET review_state='no-echo', conflict_with='no-echo',
            last_verification_result='failed', last_verified_at='2024-01-02' WHERE id=10;
        """)
        conn.execute("UPDATE facts SET domain=? WHERE id=7", (material,))
        conn.execute("UPDATE facts SET fact_key=? WHERE id=8", (material,))
        conn.execute("UPDATE facts SET fact_text=? WHERE id=9", (OLD + " " * 500 + material,))
    item, = cli("changes", "--json")["items"]
    row, = item["mentions"]
    assert (row["id"], row["review"], row["verification"], row["conflict"]) == (
        10, "unknown", "failed", True)
    assert "no-echo" not in json.dumps(row)


def test_no_database_legacy_or_unreadable_database(cli):
    assert cli("changes", "--json")["memory"] == "unavailable"
    assert "needs" in cli("changes", "--review", error=True)
    assert not _core.DB_PATH.exists()
    with closing(sqlite3.connect(_core.DB_PATH)) as conn, conn:
        conn.execute("CREATE TABLE facts(id INTEGER, domain TEXT, fact_text TEXT)")
        conn.execute("INSERT INTO facts VALUES(1, 'test', ?)", (OLD,))
    assert cli("changes", "--json")["items"][0]["mentions"][0]["review"] == "unknown"
    _core.DB_PATH.write_text("broken-private-content")
    assert "broken-private" not in cli("changes", error=True)
    assert cli("changes", "--json", "--git-only")["memory"] == "disabled"


def test_snapshot_join_and_stdin(cli, tmp_path, monkeypatch):
    import io
    path = tmp_path / "live.yaml"
    for name, value, expected in (("other", "9d", "unmatched"), ("orchid", "144h", "agrees")):
        path.write_text(manifest(value, name))
        row, = cli("changes", "--observed", str(path), "--json")["items"]
        assert row["observed"]["status"] == expected
        assert not row["review_candidate"]
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(manifest("10d").encode())))
    row, = cli("changes", "--review", "--observed", "-", "--json")["items"]
    assert row["observed"] == {"value": "10d", "status": "differs"}
    assert row["committed"] == "6d"
    path.write_text("hidden-fragment: [")
    assert "hidden-fragment" not in cli("changes", "--observed", str(path), error=True)


def test_one_snapshot_cannot_resolve_two_overlays(repo, cli, tmp_path):
    for value in ("21d", "6d"):
        commit(repo, {f"{env}/cluster.yaml": manifest(value) for env in ["east", "west"]})
    path = tmp_path / "snapshot.yaml"
    path.write_text(manifest("21d"))
    args = ["--observed", str(path), "--json", "--git-only"]
    result = cli("changes", "--review", *args)
    assert result["items"] == []
    assert result["snapshot"]["ambiguous"] == 2
    selected = cli("changes", "--review", "--path", "east", *args)
    assert selected["snapshot"]["differs"] == 1
    assert selected["items"][0]["file"] == "east/cluster.yaml"
    path.write_text(manifest("6d", "different"))
    assert cli("changes", "--review", *args)["snapshot"]["unmatched"] == 2


def test_git_ranges_and_literal_paths(cli):
    assert cli("changes", "--base", "HEAD", "--json")["detected"] == 0
    assert cli("changes", "--path", "orchid", "--json")["detected"] == 1
    assert cli("changes", "--path", "*", "--json")["detected"] == 0
    assert "lookback" in cli("changes", "--since", "0d", error=True)
    assert "History" in cli("changes", "--since", "90d", error=True)
    assert "Git" in cli("changes", "--base=--help", error=True)
    assert "bad-ref" not in cli("changes", "--head", "bad-ref", error=True)


def test_skip_dangerous_and_ambiguous_inputs(repo, cli):
    for a, b in [(1, 2), (3, 4)]:
        commit(repo, {
            "safe.json": json.dumps({"replicas": a, "password": {"replicas": b}, "other": "never_echo"}),
            "secret.yaml": f"replicas: {a}",
            "note.yaml": f"kind: Secret\napiVersion: v1\nmetadata: {{name: rose}}\nreplicas: {a}",
            "broken.yml": f"replicas: {a}\nreplicas: {b}",
            "invalid.json": '{"replicas":' + str(a) + ',"replicas":3}',
            "bad\nname.yaml": f"replicas: {a}",
            "template.yml": f"replicas: {{{{ {b} }}}}",
            "large.yaml": "a" * config.MAX_BYTES + str(a),
        })
    data = cli("changes", "--json")
    assert data["files"] == {"compared": 2, "skipped": 2, "unsupported": 4}
    row, = data["items"]
    assert (row["file"], row["field"], row["committed"]) == ("safe.json", "replicas", "3")
    assert "never_echo" not in json.dumps(data)


def test_match_named_objects_not_positions(repo, cli):
    for reverse, value in [(False, "1Gi"), (True, "512Mi")]:
        items = [{"name": "server", "memory": value}, {"name": "sidecar", "memory": "2Gi"}]
        docs = [manifest("1d"), manifest("24h" if reverse else "1d", "lilac")]
        if reverse:
            items.reverse()
            docs.reverse()
        commit(repo, {"multi.yaml": "---\n".join(docs), "pod.json": json.dumps({"containers": items})})
    item, = cli("changes", "--json")["items"]
    assert item["field"] == "containers[server].memory"
    assert item["committed"] == "512Mi"


def test_shared_namespace_does_not_identify_workload(repo, cli):
    insert("Green backup retention 21d.", "Rose backup retention 21d.")
    for value in ("21d", "6d"):
        commit(repo, {f"green/{name}.yaml": manifest(value, name) for name in ["rose", "iris"]})
    item, = cli("changes", "--review", "--json")["items"]
    assert item["file"] == "green/rose.yaml"
    assert [r["id"] for r in item["mentions"]] == [2]


@pytest.mark.parametrize("bad", [
    b"replicas: &a 1\nother: *a", b"x: {<<: {replicas: 4}}", b"replicas: 2\n---\nreplicas: 3",
    b"x: " + b"[" * 100 + b"]" * 100, b"\xff", b"timeout: !custom 99m",
])
def test_reject_unsupported_yaml(bad):
    with pytest.raises(ValueError):
        config.parse(bad)


@pytest.mark.parametrize("field,raw,expected", [
    ("activeDeadlineSeconds", 80, ("ms", 80_000)), ("retentionPolicy", "2d", ("ms", 172_800_000)),
    ("retry_window_minutes", "5", ("ms", 300_000)), ("cpu", "500m", ("millicores", 500)),
    ("retry_minutes", 10, ("ms", 600_000)), ("ttlSecondsAfterFinished", 1, ("ms", 1000)),
    ("cpu", "2", ("millicores", 2000)), ("backoffLimit", "0", ("count", 0)),
    ("memory", "1Gi", ("bytes", 1024 ** 3)), ("replicas", True, None), ("image", "2d", None),
    ("memory", "1m", None), ("timeout", "arbitrary", None),
])
def test_typed_values(field, raw, expected):
    result = config.quantity(field, raw)
    assert (result.quantity if result else None) == expected


def test_learner_and_corpus_stay_separate(cli, monkeypatch, repo):
    insert(OLD)
    before = _core.DB_PATH.read_bytes()
    now = 1_800_000_000
    monkeypatch.setattr("time.time", lambda: now)
    path = Path.home() / ".gaius" / "practice.sqlite3"
    assert "unseen" in cli("practice", "--report")
    assert not path.exists()
    initial = cli("practice", answers=["21d", "no"])
    assert "recall miss | decision correct" in initial
    immediate = cli("practice", answers=["6d", "no"])
    assert "Practice | box 0" in immediate
    now += 86400
    assert "decision miss" in cli("practice", answers=["6d", "yes"])
    now += 86400
    assert "Delayed check | box 1" in cli("practice", answers=["144h", "no"])
    now += 86399
    assert "Practice | box 1" in cli("practice", answers=["6d", "no"])
    now += 1
    assert "Practice | box 1" in cli("practice", answers=["6d", "no"])
    state, = cli("practice", "--report", "--json")["items"]
    assert (state["attempts"], state["misses"], state["box"]) == (6, 2, 1)
    assert "committed" not in state
    assert _core.DB_PATH.read_bytes() == before
    assert path.stat().st_mode & 0o077 == 0
    assert b"orchid" not in path.read_bytes()
    commit(repo, {"orchid/cluster.yaml": manifest("9d")})
    assert "unseen" in cli("practice", "--report")
    assert "box 1" in cli("practice", "--report", "--head", "HEAD^")


def test_concurrent_attempts_cannot_both_take_delayed_credit(repo, monkeypatch):
    path = Path.home() / "practice.sqlite3"
    change, = changes.discover(repo)[-1]
    item = _item(repo, change)
    now = 1_800_000_000
    monkeypatch.setattr("time.time", lambda: now)
    first = record_recall(path, item, now, False)
    assert record_decision(path, item, first, True) == (False, 0)
    now += 86400
    with ThreadPoolExecutor(2) as pool:
        older, newer = sorted(pool.map(lambda _: record_recall(path, item, now, True), range(2)))
    with pytest.raises(changes.ScanError, match="no longer current"):
        record_decision(path, item, older, True)
    assert record_decision(path, item, newer, True) == (False, 0)
    state, = report(path, repo, [change])
    assert (state["attempts"], state["misses"], state["box"]) == (3, 1, 0)
    now += 86400
    attempt = record_recall(path, item, now, True)
    assert record_decision(path, item, attempt, True) == (True, 1)
    with pytest.raises(changes.ScanError, match="no longer current"):
        record_decision(path, item, attempt, True)
    now += 86400
    attempt = record_recall(path, item, now, True)
    assert record_decision(path, item, attempt, False) == (True, 0)


def test_wrong_action_resets_box_and_cancel_reveals_nothing(repo, cli, monkeypatch, capsys):
    change, = changes.discover(repo)[-1]
    assert _challenge(change)[1] is False
    reverse = changes.Change(change.file, change.resource, change.path, change.new, change.old)
    assert _challenge(reverse)[1] is True
    assert _item(repo, change) != _item(repo, reverse)
    assert "Choose" in cli("practice", "--item", "0", error=True)
    def abort(prompt):
        assert "6d" not in prompt
        raise EOFError
    monkeypatch.setattr("builtins.input", abort)
    monkeypatch.setattr(sys, "argv", ["gaius", "practice", "--repo", str(repo)])
    with pytest.raises(SystemExit):
        _core.main()
    # The commit ID may contain the hex digits "6d".
    assert not re.search(r"\b6d\b", capsys.readouterr().out)
    assert "unseen" in cli("practice", "--report")


def test_history_cannot_be_linked_to_facts(cli):
    insert(OLD)
    before = _core.DB_PATH.read_bytes()
    path = Path.home() / ".gaius" / "practice.sqlite3"
    path.parent.mkdir()
    path.hardlink_to(_core.DB_PATH)
    assert "separate" in cli("practice", error=True)
    assert _core.DB_PATH.read_bytes() == before


def test_history_cannot_create_missing_corpus(cli, monkeypatch):
    path = Path.home() / ".gaius" / "practice.sqlite3"
    monkeypatch.setattr(_core, "DB_PATH", path)
    assert "separate" in cli("practice", error=True)
    assert not path.exists()


def test_distinct_paths_with_same_scope_need_review(repo):
    insert(OLD)
    change, = changes.discover(repo)[-1]
    other = changes.Change("other/orchid.yaml", change.resource, change.path, change.old, change.new)
    hits = memory.evidence(_core.DB_PATH, [change, other])
    assert [rows[0]["mentions"] for rows in hits.values()] == ["ambiguous", "ambiguous"]


def test_duration_requires_units_or_assignment(repo, cli):
    for minutes in (12, 33):
        commit(repo, {"orchid.yaml": f"retry_minutes: {minutes}\n"})
    insert("Orchid retries 12 jobs at once.", "Orchid retries 12% of jobs.",
           "Orchid retry window lasts 12 minutes.", 'Orchid "retry_minutes": 12',
           "Orchid retries at 33m.", "Orchid retry interval lasts 720 seconds.")
    row, = cli("changes", "--json")["items"]
    assert [(m["id"], m["mentions"]) for m in row["mentions"]] == [
        (3, "previous"), (4, "previous"), (5, "committed"), (6, "previous")]


def test_sibling_container_mentions_need_disambiguation(repo, cli):
    for size in ("2Gi", "4Gi"):
        containers = [{"name": name, "memory": size} for name in ("red", "blue")]
        commit(repo, {"orchid.json": json.dumps({"containers": containers})})
    insert("Orchid needs 2Gi memory.", "Orchid red needs 2Gi memory.")
    blue, red = cli("changes", "--json")["items"]
    assert [(m["id"], m["mentions"]) for m in blue["mentions"]] == [(1, "ambiguous")]
    assert [(m["id"], m["mentions"]) for m in red["mentions"]] == [
        (1, "ambiguous"), (2, "previous")]
    assert cli("changes", "--review", "--json")["items"] == [red]


def test_real_ingestion_changes_the_first_exercise(tmp_path):
    # The fixture runs retire under its own HOME and ignores inherited Gaius overrides.
    example = Path(__file__).resolve().parents[1] / "examples" / "changes" / "demo.py"
    sentinel = tmp_path / "sentinel.db"
    sentinel.write_bytes(b"never initialize")
    def demo(*args, answers=""):
        return subprocess.run(
            [sys.executable, str(example), *args], cwd=tmp_path, input=answers,
            env={"PATH": os.environ["PATH"], "HOME": str(tmp_path), "GAIUS_DB_PATH": str(sentinel)},
            text=True, capture_output=True, check=True, timeout=30,
        ).stdout
    assert "1 review candidate." in demo()
    plain = demo("--practice", "--git-only", answers="3\nyes\n")
    guided = demo("--practice", answers="6d\nno\n")
    assert plain.startswith("api.json workers")
    assert guided.startswith("orchid.yaml")
    assert "recall correct | decision correct" in plain and "recall correct | decision correct" in guided
    assert sentinel.read_bytes() == b"never initialize"
    assert not (tmp_path / ".gaius").exists()


def test_skip_empty_yaml_documents_only(repo, cli):
    for replicas in (2, 1):
        commit(repo, {"orchid.yaml": f"---\n# header\n---\nreplicas: {replicas}\n---\n# footer\n"})
    result = cli("changes", "--json")
    assert result["files"]["compared"] == 1
    assert [(i["previous"], i["committed"]) for i in result["items"]] == [("2", "1")]
    for malformed in (b"---\n''\n---\nreplicas: 3", b"replicas: 2\n---\ntrue"):
        with pytest.raises(ValueError):
            config.parse(malformed)


def test_scope_requires_an_exact_workload(repo, cli):
    for old in (True, False):
        doc = manifest("21d" if old else "6d")
        commit(repo, {"shared/namespace.yaml": doc})
    insert(OLD, "Orchid-staging backup retention is 21d.",
           "Orchid_stage backup retention is 21d.",
           "In the green namespace, Rose backup retention is 21 days.",
           "OPERATOR_NAMESPACE backup retention is 21 days.",
           "Shared backup retention is 21 days.")
    row, = cli("changes", "--json")["items"]
    assert [r["id"] for r in row["mentions"]] == [1]


def test_stable_backup_destination_can_identify_its_retention(repo, cli):
    for old in (True, False):
        docs = []
        for name in ("orchid", "iris"):
            bucket = "winter-copies" if name == "orchid" or old else "summer-copies"
            docs.append(manifest("21d" if old else "6d", name) +
                        f"    store:\n      destinationPath: s3://{bucket}/\n")
        commit(repo, {"garden.yaml": "---\n".join(docs)})
    insert("Backups go to s3://winter-copies, 21d retention.",
           "Backups go to s3://winter-copies-test, 21d retention.")
    result = cli("changes", "--review", "--json")
    row, = result["items"]
    assert row["resource"][-1] == "orchid"
    assert [r["id"] for r in row["mentions"]] == [1]
    assert "winter-copies" not in json.dumps(result)


def test_unrelated_quantities_are_not_evidence_for_either_side(cli):
    insert("Orchid nightly backup takes 2 hours and retention is 21 days.",
           "Orchid backup retention was last audited 21 days ago.",
           "Orchid backup retention moved from 21 days to 6 days.",
           "Orchid backup retention 21 days, now 12 days.",
           "Orchid backup runs for 21 days and retention is 6 days.",
           "Orchid backup retention is 21d and jobs finish after 6 days.",
           "Orchid backup retention was 21d, changed to 6d.")
    row, = cli("changes", "--json")["items"]
    assert [(m["id"], m["mentions"]) for m in row["mentions"]] == [
        (1, "previous"), (3, "mixed"), (4, "mixed"), (5, "committed"),
        (6, "previous"), (7, "mixed")]


def test_replica_counts_and_deadlines_ignore_issue_numbers_and_elapsed_time(repo, cli):
    for n in (1, 2):
        commit(repo, {"orchid.yaml": f"replicas: {n}\nactiveDeadlineSeconds: {3600*n}\n"})
    insert("PR #322 rolls the 1-replica Orchid deployment.",
           "Orchid had failed for 18 days against a 1-hour activeDeadlineSeconds.",
           "Orchid replicas=1 (line 599).", "Orchid PR #1 changes replicas.")
    deadline, replicas = cli("changes", "--review", "--json")["items"]
    assert [r["id"] for r in deadline["mentions"]] == [2]
    assert [r["id"] for r in replicas["mentions"]] == [1, 3]


def test_resource_blocks_keep_requests_and_limits_separate(repo, cli):
    for n in (1, 2):
        commit(repo, {"orchid.json": json.dumps({"resources": {
            "limits": {"cpu": n, "memory": str(n) + "Gi"},
            "requests": {"cpu": str(50*n) + "m", "memory": str(256*n) + "Mi"}}})})
    insert('Orchid {"limits":{"cpu":"2","memory":"2Gi"},"requests":{"cpu":"50m","memory":"256Mi"}}')
    rows = cli("changes", "--json")["items"]
    assert [r["mentions"][0]["mentions"] for r in rows] == [
        "committed", "committed", "previous", "previous"]


def test_storage_rollout_and_workflow_timeouts(repo, cli):
    for n in (1, 2):
        commit(repo, {".forgejo/workflows/check.yml": f"jobs:\n  test:\n    timeout-minutes: {n*5}",
                      ".github/workflows/ci.yml": f"timeout-minutes: {n*5}",
                      ".hidden/private.yml": f"replicas: {n}",
                      "volume.yaml": f"storage:\n  size: {n*80}Gi\nrollingUpdate:\n  maxUnavailable: {n}",
                      "other.yaml": f"size: {n}Gi\nother:\n  size: {n}Gi"})
    fields = [r["field"] for r in cli("changes", "--json")["items"]]
    assert fields == ["jobs.test.timeout-minutes", "timeout-minutes",
                      "rollingUpdate.maxUnavailable", "storage.size"]


def test_equivalent_units_and_unsupported_numeric_scalars(repo, cli):
    for old in (True, False):
        commit(repo, {"duration.yaml": ("retention: 14d\ntimeout: 1m30s\ncpu: 1500m" if old else
                                        "retention: 2w\ntimeout: 90s\ncpu: 1.5"),
                      "orchid.json": json.dumps({"memory": "512Mi" if old else "1G",
                                                 "cpu": "500m" if old else 1.5,
                                                 "timeout": "30s" if old else "1m30s",
                                                 "maxUnavailable": 2 if old else "10%"})})
    result = cli("changes", "--json")
    assert [(i["field"], i["committed"]) for i in result["items"]] == [
        ("cpu", "1.5"), ("memory", "1G"), ("timeout", "1m30s")]
    assert result["unsupported_values"] == 1
    assert "10%" not in json.dumps(result)
    assert config.quantity("cpu", "1.0004") is None
    assert config.quantity("timeout", "1s2m") is None
    assert config.quantity("timeout", "1h2h") is None
    assert config.quantity("timeout", "1m-30s") is None
    assert config.quantity("timeout", "1m30s").quantity == ("ms", 90_000)


@pytest.mark.parametrize("field,old,new,fragment", [
    ("replicas", "0", "1", "replacement"),
    ("replicas", "1", "4", "keep serving"),
    ("maxUnavailable", "1", "2", "unavailable pods"),
    ("activeDeadlineSeconds", "60", "120", "job"),
    ("workers", "2", "3", "tasks"),
    ("resources.requests.cpu", "0.25", "500m", "scheduling"),
    ("resources.limits.memory", "500Mi", "1Gi", "limit"),
    ("storage.size", "80Gi", "200Gi", "storage"),
])
def test_decision_changes_with_the_commit(field, old, new, fragment):
    path = tuple(field.split("."))
    low, high = (config.quantity(path[-1], value) for value in (old, new))
    up = _challenge(changes.Change("orchid.yaml", (), path, low, high))
    down = _challenge(changes.Change("orchid.yaml", (), path, high, low))
    assert fragment in up[0] and up[0] == down[0]
    if field == "resources.requests.cpu":
        assert "375 CPU millicores" in up[0]
    expected = field not in {"maxUnavailable", "activeDeadlineSeconds", "resources.limits.memory"}
    assert up[1] is expected and down[1] is not expected
    assert up[2] == down[2] and up[2]


def test_commands_and_preview_history(cli):
    assert cli("changes", "--json")["schema"] == "gaius.changes.v1"
    assert "report" in cli("practice", "--json", error=True)
    assert "item" in cli("practice", "--report", "--item", "1", error=True)
    cli("practice", answers=["21d", "no"])
    path = Path.home() / ".gaius" / "practice.sqlite3"
    path.rename(path.with_name("gym.sqlite3"))
    cli("practice", answers=["6d", "no"])
    state, = cli("practice", "--report", "--json")["items"]
    assert state["attempts"] == 2 and state["misses"] == 1 and state["box"] == 0
    assert not path.exists()


def test_memory_units_and_exact_names(repo, cli):
    for old in (True, False):
        commit(repo, {"orchid.yaml": ("cpu: 1.5\nmemory: 1G\ntimeout: 90s\nretention: 14d" if old else
                                      "cpu: 2\nmemory: 2G\ntimeout: 30s\nretention: 1w")})
    insert("Orchid cpu 1.5.", "Orchid memory 1G.", "Orchid timeout is 1m30s.",
           "Orchid retention is 2 weeks.", "Orchid.staging retention is 2w.",
           "orchid.yaml retention: 1w.", "Orchid retention is 2 weeks ago.",
           "Orchid cpu 1.5001.", "NotOrchid retention 2w.", "Orchid retention 1w/2w.",
           "Orchid cpu 1500 minutes.")
    rows = cli("changes", "--json")["items"]
    assert {r["field"]: [m["id"] for m in r["mentions"]] for r in rows} == {
        "cpu": [1], "memory": [2], "retention": [4, 6], "timeout": [3]}


def test_retry_duration_describes_the_action(repo, cli):
    for n in (15, 30):
        commit(repo, {"orchid.json": json.dumps({"retry_minutes": n})})
    insert("Orchid retries failed deliveries for 15 minutes before manual review.",
           "Orchid retries stalled requests for 30 minutes before alerting.",
           "Orchid retries were last tested for 15 minutes.",
           "Orchid retries failed deliveries for 30 minutes or 15 minutes.",
           "Orchid last retried a request 15 minutes ago.")
    row, = cli("changes", "--json")["items"]
    assert [(m["id"], m["mentions"]) for m in row["mentions"]] == [
        (1, "previous"), (2, "committed"), (4, "mixed")]


def test_same_name_in_different_namespaces_and_kinds(repo, cli):
    def deployment(ns, n):
        return (f"apiVersion: apps/v1\nkind: Deployment\n"
                f"metadata: {{name: checkout, namespace: {ns}}}\nspec:\n  replicas: {n}\n")
    for n in (3, 5):
        commit(repo, {"prod.yaml": deployment("prod", n), "staging.yaml": deployment("staging", 3)})
    insert("In the staging namespace, checkout replicas is 3 and stays there.",
           "In the prod namespace, checkout replicas is 3.",
           "Deployment/staging/checkout replicas: 3.",
           "Deployment/prod/checkout replicas: 3.",
           "StatefulSet/checkout replicas: 3.",
           "StatefulSet checkout replicas: 3.",
           "Deployment/checkout replicas: 3.",
           "namespace: staging, checkout replicas: 3.",
           "checkout replicas: 3 in namespace prod.",
           "checkout replicas: 3 in namespace staging.",
           "staging/checkout replicas: 3.",
           "prod/checkout replicas: 3.",
           "kubectl -n staging get deployment checkout replicas=3.",
           "kubectl get deployment checkout --namespace=prod replicas=3.",
           "checkout replicas=3 in the green-1 namespace.")
    row, = cli("changes", "--review", "--json")["items"]
    assert row["resource"][2:] == ["prod", "checkout"]
    assert [m["id"] for m in row["mentions"]] == [2, 4, 7, 9, 12, 14]
    with closing(sqlite3.connect(_core.DB_PATH)) as conn, conn:
        conn.execute("DELETE FROM facts WHERE id != 1")
    assert not cli("changes", "--review", "--json")["items"]
    for n in (3, 4):
        commit(repo, {"prod.yaml": deployment("prod", n), "staging.yaml": deployment("staging", n)})
    with closing(sqlite3.connect(_core.DB_PATH)) as conn, conn:
        conn.execute("INSERT INTO facts(fact_text) VALUES('checkout replicas: 3')")
    prod, staging = cli("changes", "--json")["items"]
    assert [m["mentions"] for m in prod["mentions"]] == ["ambiguous"]
    assert [m["mentions"] for m in staging["mentions"]] == ["previous", "ambiguous"]


@pytest.mark.parametrize("key,committed,typed", [
    ("retentionPolicy", "7d", "7 days"), ("retentionPolicy", "7d", "7 d"),
    ("retentionPolicy", "7d", "7D"), ("retentionPolicy", "7d", "1 week"),
    ("retentionPolicy", "7d", "168 HOURS"), ("timeout", "90m", "1 hour 30 minutes"),
    ("activeDeadlineSeconds", "43200", "12 hours"), ("memory", "512Mi", "512 Mi"),
    ("memory", "512Mi", "512MiB"), ("memory", "512Mi", "0.5 GiB"),
    ("size", "200Gi", "200 GiB"), ("memory", "1G", "1 GB"),
    ("memory", "1G", "1 gb"), ("memory", "512Mi", "512 mib"),
    ("cpu", "500m", ".5"), ("cpu", "500m", "500 m"),
    ("cpu", "500m", "500 millicores"), ("cpu", "500m", "0.5 cores"),
])
def test_human_answers_leave_configuration_grammar_strict(key, committed, typed):
    from gaius.change_review.practice import _answer
    expected = config.quantity(key, committed)
    assert _answer(key, typed) == expected.quantity
    assert config.quantity(key, typed) is None


def test_human_answers_are_exact_and_typed():
    from gaius.change_review.practice import _answer
    assert _answer("memory", "512 MB") != _answer("memory", "512 Mi")
    assert _answer("retention", "0.857 weeks") != _answer("retention", "6d")
    assert _answer("cpu", "500") != _answer("cpu", "500m")
    for key, text in (("cpu", "2 days"), ("cpu", "500M"), ("memory", "512m"),
                      ("memory", "1MİB"),
                      ("memory", "512"), ("retention", "7"),
                      ("replicas", "2 Mi"), ("timeout", "1 2 minutes"), ("size", "1e2 Gi"),
                      ("timeout", "1 hour and then 2 minutes"), ("memory", "1 " + "0" * 1000)):
        assert _answer(key, text) is None


def test_skip_before_recall_is_neutral(cli, monkeypatch):
    now = 1_800_000_000
    monkeypatch.setattr("time.time", lambda: now)
    path = Path.home() / ".gaius" / "practice.sqlite3"
    assert "Skipped" in cli("practice", answers=[""])
    assert not path.exists()
    for _ in range(3):
        assert "recall correct | decision correct" in cli("practice", answers=["6 days", "no"])
        now += 3 * 86400
    before = cli("practice", "--report", "--json")
    assert before["items"][0]["box"] == 2
    for inputs in (["  "], ["wrong units", ""]):
        output = cli("practice", answers=inputs)
        assert "Skipped" in output and "sets " not in output and "Answer " not in output
        assert before == cli("practice", "--report", "--json")
    result = cli("practice", answers=["six", "144 hours", "n"])
    assert "Delayed check | box 3" in result
    assert "box 0 | recall miss | decision miss" in cli("practice", answers=["?", "?"])


@pytest.mark.parametrize("value,misses,box", [("8 days", 1, 0), ("?", 1, 0), ("6d", 0, 2)])
def test_skipping_decision_keeps_recall_and_restarts_wait(cli, monkeypatch, value, misses, box):
    now = 1_800_000_000
    monkeypatch.setattr("time.time", lambda: now)
    for _ in range(3):
        cli("practice", answers=["6d", "no"])
        now += 3 * 86400
    output = cli("practice", answers=[value, "maybe", ""])
    assert "Skipped" in output and "sets " not in output and "Answer " not in output
    state, = cli("practice", "--report", "--json")["items"]
    assert (state["attempts"], state["misses"], state["box"]) == (4, misses, box)
    assert state["due"] == now + (2 if box == 2 else 1) * 86400
    assert f"Practice | box {box}" in cli("practice", answers=["6d", "no"])
    retry, = cli("practice", "--report", "--json")["items"]
    assert (retry["attempts"], retry["misses"], retry["box"]) == (5, misses, box)
    now = retry["due"]
    assert f"Delayed check | box {box + 1}" in cli("practice", answers=["6d", "no"])


@pytest.mark.parametrize("interrupt", [EOFError, KeyboardInterrupt])
def test_recall_is_durable_before_decision_prompt(repo, cli, monkeypatch, capsys, interrupt):
    path = Path.home() / ".gaius" / "practice.sqlite3"

    def cancel(prompt):
        if prompt.startswith("Value"):
            return "8 days"
        # A different connection must see the miss even if this process dies here.
        assert path.exists()
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute("SELECT recall, decision, box FROM attempts").fetchall() == [(0, None, 0)]
        raise interrupt

    monkeypatch.setattr("builtins.input", cancel)
    monkeypatch.setattr(sys, "argv", ["gaius", "practice", "--repo", str(repo)])
    with pytest.raises(SystemExit, match="2"):
        _core.main()
    result = capsys.readouterr()
    assert "saved" in result.err and "Answer " not in result.out
    state, = cli("practice", "--report", "--json")["items"]
    assert (state["attempts"], state["misses"]) == (1, 1)


def test_interrupted_history_initialization(cli):
    path = Path.home() / ".gaius" / "practice.sqlite3"
    path.parent.mkdir()
    path.touch(mode=0o600)
    assert "unseen" in cli("practice", "--report")
    assert path.stat().st_size == 0
    assert "recall correct" in cli("practice", answers=["6d", "no"])


def test_history_follows_the_worktree_from_a_subdirectory(cli, repo, monkeypatch, capsys):
    cli("practice", answers=["8 days", ""])
    monkeypatch.chdir(repo / "orchid")
    monkeypatch.setattr(sys, "argv", ["gaius", "practice", "--report", "--json"])
    _core.main()
    state, = json.loads(capsys.readouterr().out)["items"]
    assert (state["attempts"], state["misses"]) == (1, 1)


def test_environment_words_kinds_and_source_locations(repo, cli):
    for replicas in (1, 2):
        commit(repo, {"web.yaml": "apiVersion: apps/v1\nkind: Deployment\n"
                      "metadata: {namespace: prod, name: web}\nspec:\n"
                      f"  replicas: {replicas}\n"})
    insert("The staging web deployment runs 1 replica.",
           "The prod web deployment runs 1 replica.",
           "The web CronJob keeps 1 replica of its history.",
           "web.yaml:97 replicas: 1", "web.yaml:97:12 replicas: 1",
           "web.yaml:2 replicas: 1", "web.yaml:1 replicas: 2",
           "The production web deployment runs 1 replica.",
           "The web deployment in staging runs 1 replica.",
           "web.yaml:97 replicas: 1 to 2.",
           "In staging, web replicas is 1.", "web replicas is 1 in staging.",
           "web replicas is 1 on staging.", "web (staging) replicas: 1",
           "web.yaml line 12 replicas: 1", "web.yaml line 1: replicas checked",
           "In production, web replicas is 1.", "web (prod) replicas: 1",
           "web.yml lines 42-44 replicas: 2", "web.yaml line 1: replicas: 2")
    row, = cli("changes", "--json")["items"]
    assert [(m["id"], m["mentions"]) for m in row["mentions"]] == [
        (2, "previous"), (4, "previous"), (5, "previous"), (6, "previous"),
        (7, "committed"), (8, "previous"), (10, "mixed"), (15, "previous"),
        (17, "previous"), (18, "previous"), (19, "committed"), (20, "committed")]


def test_change_direction_alone_does_not_give_the_decision():
    assert config.quantity("timeout", "1.5ms") is None
    assert _challenge(changes.Change("a.yaml", (), ("timeout",), config.quantity("timeout", "1ms"),
                                     config.quantity("timeout", "2ms")))[1] is True
    def decide(key, old, new):
        return _challenge(changes.Change("a.yaml", (), (key,), config.quantity(key, old),
                                         config.quantity(key, new)))[1]
    assert {decide("workers", 1, 3), decide("maxUnavailable", 1, 3)} == {True, False}
    assert {decide("workers", 3, 1), decide("maxUnavailable", 3, 1)} == {True, False}


def test_public_incident_rebuilds_offline(tmp_path):
    folder = Path(__file__).resolve().parents[1] / "examples" / "quartz"
    sentinel = tmp_path / "untouched.db"
    result = subprocess.run(
        [sys.executable, "-IB", "-m", "unittest", "discover", "-v", "-s", str(folder / "tests")],
        cwd=tmp_path, capture_output=True, text=True, timeout=180,
        env={"HOME": str(tmp_path), "GAIUS_DB_PATH": str(sentinel), "PATH": os.defpath},
    )
    assert result.returncode == 0 and "test_pinned_git_values_with_no_current_note" in result.stderr, result.stderr
    assert not sentinel.exists() and not (tmp_path / ".gaius").exists()
