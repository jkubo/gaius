"""Typed done checks (concord #46, J 2026-11-25): a task closes when its check passes, not on
the session's say-so. Born from Ken's GCP access asks: the ChatOps record read "no change"
after the role WAS granted, and nothing could tell the record was wrong."""
import json
import sqlite3

import pytest

import gaius.concord as cc
import gaius.concord_checks as ck

PROJECT, MEMBER, ROLE = "app-example-oauth", "user:ken@example.com", "roles/oauthconfig.editor"


def _policy(*bindings):
    return json.dumps({"bindings": [{"role": r, "members": m} for r, m in bindings]})


class _Sh:
    """Records argv and answers from a table keyed on the argv's first words."""
    def __init__(self, answers):
        self.answers, self.calls = answers, []

    def __call__(self, argv):
        self.calls.append(argv)
        for prefix, ans in self.answers.items():
            if tuple(argv[:len(prefix)]) == prefix:
                return ans
        raise AssertionError(f"unexpected argv {argv}")


# ── grammar: a spec can never become a command ─────────────────────────────────────────

@pytest.mark.parametrize("args", [
    ("x; rm -rf ~", MEMBER, ROLE),
    (PROJECT, "ken@example.com", ROLE),            # no member type prefix
    (PROJECT, "user:ken@example.com $(id)", ROLE),
    (PROJECT, MEMBER, "roles/owner --impersonate"),
    (PROJECT, MEMBER, "editor"),
])
def test_iam_binding_refuses_arguments_outside_the_grammar(args):
    with pytest.raises(ck.CheckError):
        ck.iam_binding(*args)


@pytest.mark.parametrize("ref,keys", [
    ("../etc/passwd", []), ("app", []), ("app/Bad_Name", []), ("app/ok", ["$(id)"]),
    ("app/ok", ["a b"]),
])
def test_k8s_secret_refuses_arguments_outside_the_grammar(ref, keys):
    with pytest.raises(ck.CheckError):
        ck.k8s_secret_synced(ref, keys)


def test_a_stored_spec_with_an_extra_field_is_inconclusive_not_run():
    sh = _Sh({})
    spec = dict(ck.iam_binding(PROJECT, MEMBER, ROLE), argv="sh -c id")
    verdict, ev = ck.run(spec, sh=sh)
    assert verdict == ck.INCONCLUSIVE and "invalid check" in ev and sh.calls == []


# ── iam-binding ─────────────────────────────────────────────────────────────────────────

def test_iam_binding_passes_only_on_the_exact_role_and_member():
    spec = ck.iam_binding(PROJECT, MEMBER, ROLE)
    sh = _Sh({("gcloud",): (0, _policy((ROLE, [MEMBER])), "")})
    assert ck.run(spec, sh=sh)[0] == ck.PASS
    assert sh.calls == [["gcloud", "projects", "get-iam-policy", PROJECT, "--format=json"]]
    other = _Sh({("gcloud",): (0, _policy((ROLE, ["user:else@example.com"]),
                                          ("roles/viewer", [MEMBER])), "")})
    verdict, ev = ck.run(spec, sh=other)
    assert verdict == ck.FAIL and "lacks roles/oauthconfig.editor" in ev and "roles/viewer" in ev


def test_iam_binding_auth_failure_is_inconclusive_never_pass():
    sh = _Sh({("gcloud",): (1, "", "ERROR: Reauthentication failed. cannot prompt\n")})
    verdict, ev = ck.run(ck.iam_binding(PROJECT, MEMBER, ROLE), sh=sh)
    assert verdict == ck.INCONCLUSIVE and "Reauthentication failed" in ev


# ── k8s-secret-synced ───────────────────────────────────────────────────────────────────

def _es(ready="True", reason="SecretSynced", target=""):
    spec = {"target": {"name": target}} if target else {}
    return json.dumps({"spec": spec, "status": {"conditions": [
        {"type": "Ready", "status": ready, "reason": reason, "message": "m"}]}})


def test_k8s_secret_checks_ready_and_key_names_never_values():
    spec = ck.k8s_secret_synced("app/api-env", ["A_KEY", "B_KEY"])
    secret = json.dumps({"data": {"A_KEY": "c2VjcmV0LXZhbHVl", "B_KEY": "eA=="}})
    sh = _Sh({("kubectl", "-n", "app", "get", "externalsecret"): (0, _es(target="api-secret"), ""),
              ("kubectl", "-n", "app", "get", "secret"): (0, secret, "")})
    verdict, ev = ck.run(spec, sh=sh)
    assert verdict == ck.PASS and "c2VjcmV0" not in ev and "secret-value" not in ev
    assert sh.calls[1] == ["kubectl", "-n", "app", "get", "secret", "api-secret", "-o", "json"]
    missing = _Sh({("kubectl", "-n", "app", "get", "externalsecret"): (0, _es(), ""),
                   ("kubectl", "-n", "app", "get", "secret"): (0, json.dumps({"data": {"A_KEY": "x"}}), "")})
    verdict, ev = ck.run(spec, sh=missing)
    assert verdict == ck.FAIL and "missing keys: B_KEY" in ev


def test_k8s_secret_not_ready_or_absent_fails_and_api_error_is_inconclusive():
    spec = ck.k8s_secret_synced("app/api-env")
    not_ready = _Sh({("kubectl",): (0, _es("False", "SecretSyncedError"), "")})
    assert ck.run(spec, sh=not_ready)[0] == ck.FAIL
    absent = _Sh({("kubectl",): (1, "", 'Error from server (NotFound): externalsecrets "x" not found')})
    assert ck.run(spec, sh=absent)[0] == ck.FAIL
    down = _Sh({("kubectl",): (1, "", "Unable to connect to the server: dial tcp: i/o timeout")})
    assert ck.run(spec, sh=down)[0] == ck.INCONCLUSIVE


# ── http (local gate; the board runs the same check) ────────────────────────────────────

class _Resp:
    def __init__(self, status, body):
        self.status, self._body = status, body

    def read(self, n):
        return self._body[:n]


class _Opener:
    def __init__(self, resp):
        self.resp = resp

    def open(self, req, timeout):
        return self.resp


def test_http_check_status_and_marker():
    spec = ck.http("https://example.com/x", contains="build-42")
    assert ck.run(spec, opener=_Opener(_Resp(200, b"<p>build-42</p>")))[0] == ck.PASS
    assert ck.run(spec, opener=_Opener(_Resp(200, b"<p>build-41</p>")))[0] == ck.FAIL
    assert ck.run(ck.http("https://example.com/x", status=204),
                  opener=_Opener(_Resp(200, b"")))[0] == ck.FAIL


# ── the CLI: mapping to the board, and the done gate ────────────────────────────────────

def test_flags_map_to_board_acceptance(monkeypatch):
    calls = []
    monkeypatch.setattr(cc, "_tasks_post", lambda path, body, *a: (
        calls.append(body), (201, {"task": {"repo": cc.TASKS_REPO, "issue_number": len(calls)}}))[1])
    monkeypatch.setattr(cc, "_seat", lambda: "operator")
    monkeypatch.setattr(cc, "_bus_enabled", lambda ns: True)
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "A")
    import tempfile, os
    monkeypatch.setenv("GAIUS_CONCORD_DB", os.path.join(tempfile.mkdtemp(), "c.db"))
    cc.cmd_concord(["task", "add", "a", "--accept-http", "https://example.com/", "--contains", "m",
                    "--status", "201"])
    cc.cmd_concord(["task", "add", "b", "--accept-pr", "app-dev-oms/x#7", "--forge", "github",
                    "--deployed-url", "https://example.com/", "--contains", "v7"])
    cc.cmd_concord(["task", "add", "c", "--accept-iam-binding", PROJECT, MEMBER, ROLE])
    acc = [c["acceptance"] for c in calls]
    assert acc[0] == {"kind": "http", "url": "https://example.com/", "status": 201, "contains": "m"}
    assert acc[1] == {"kind": "pr_merged", "repo": "app-dev-oms/x", "pr": 7, "forge": "github",
                      "url": "https://example.com/", "contains": "v7"}
    assert acc[2]["kind"] == "predicate" and acc[2]["repo"] == cc.TASKS_REPO
    assert json.loads(acc[2]["predicate"][len(ck.PREDICATE_PREFIX):]) == ck.iam_binding(PROJECT, MEMBER, ROLE)


@pytest.mark.parametrize("argv", [
    ["--contains", "x"],                                   # no kind to attach to
    ["--accept-human", "J", "--contains", "x"],
    ["--accept-http", "https://example.com/", "--key", "K"],
    ["--accept-k8s-secret", "app/x", "--deployed-url", "https://example.com/"],
])
def test_a_stray_modifier_is_an_error_never_dropped(tmp_path, argv, capsys):
    with pytest.raises(SystemExit) as e:
        cc.cmd_concord(["--db", str(tmp_path / "c.db"), "task", "add", "t"] + argv)
    # the modifier is a known flag; the refusal names the kind it needs (not argparse's
    # "unrecognized arguments", which is what a build without these flags says)
    assert e.value.code == 2 and " needs --" in capsys.readouterr().err


def _status(db, tid):
    return sqlite3.connect(db).execute("SELECT status FROM pool_tasks WHERE id=?", (tid,)).fetchone()[0]


def test_done_refuses_until_the_check_passes_then_records_its_evidence(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "c.db")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "A")
    cc.cmd_concord(["--db", db, "task", "add", "grant", "--accept-iam-binding", PROJECT, MEMBER, ROLE])
    verdicts = iter([(ck.FAIL, "lacks it"), (ck.INCONCLUSIVE, "Reauthentication failed"),
                     (ck.PASS, f"{PROJECT}: {MEMBER} has {ROLE}")])
    seen = []
    monkeypatch.setattr(cc.checks, "run", lambda spec: (seen.append(spec), next(verdicts))[1])
    for _ in range(2):
        with pytest.raises(SystemExit) as e:
            cc.cmd_concord(["--db", db, "task", "done", "1", "--evidence", "I did it"])
        assert e.value.code == 1 and _status(db, 1) == "open"
    assert "not closed" in capsys.readouterr().err
    closed = []
    real_close = cc._task_close
    monkeypatch.setattr(cc, "_task_close", lambda conn, tid, st, sid, note="", remote=False: (
        closed.append(note), real_close(conn, tid, st, sid, note, remote))[1])
    cc.cmd_concord(["--db", db, "task", "done", "1", "--evidence", "granted 11-25"])
    assert _status(db, 1) == "done"
    assert closed[0].startswith(f"check iam-binding {PROJECT} {MEMBER} {ROLE}: {PROJECT}: {MEMBER} has")
    assert closed[0].endswith("| granted 11-25")
    assert seen[0] == ck.iam_binding(PROJECT, MEMBER, ROLE)


def test_done_without_a_typed_check_closes_as_before(tmp_path, monkeypatch):
    db = str(tmp_path / "c.db")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "A")
    cc.cmd_concord(["--db", db, "task", "add", "plain"])
    monkeypatch.setattr(cc.checks, "run", lambda spec: pytest.fail("no check to run"))
    cc.cmd_concord(["--db", db, "task", "done", "1"])
    assert _status(db, 1) == "done"


def test_accept_replaces_the_check_and_a_human_check_clears_it(tmp_path, monkeypatch):
    db = str(tmp_path / "c.db")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "A")
    cc.cmd_concord(["--db", db, "task", "add", "t", "--accept-k8s-secret", "app/x", "--key", "A"])
    lc = lambda: sqlite3.connect(db).execute("SELECT local_check FROM pool_tasks WHERE id=1").fetchone()[0]
    assert json.loads(lc()) == ck.k8s_secret_synced("app/x", ["A"])
    with pytest.raises(SystemExit):
        cc.cmd_concord(["--db", db, "task", "accept", "1", "--accept-human", "J"])
    assert lc() == ""


def test_verify_flags_drift_on_a_done_task_and_publishes_a_major_finding(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "c.db")
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "A")
    cc.cmd_concord(["--db", db, "task", "add", "grant", "--accept-iam-binding", PROJECT, MEMBER, ROLE])
    monkeypatch.setattr(cc.checks, "run", lambda spec: (ck.PASS, "has it"))
    cc.cmd_concord(["--db", db, "task", "done", "1"])
    capsys.readouterr()
    with pytest.raises(SystemExit) as e:
        cc.cmd_concord(["--db", db, "task", "verify", "--json"])
    assert e.value.code == 0 and json.loads(capsys.readouterr().out)[0]["verdict"] == "pass"
    monkeypatch.setattr(cc.checks, "run", lambda spec: (ck.FAIL, "role revoked"))
    with pytest.raises(SystemExit) as e:
        cc.cmd_concord(["--db", db, "task", "verify", "--finding"])
    assert e.value.code == 1
    row = sqlite3.connect(db).execute("SELECT severity, summary FROM findings").fetchone()
    assert row[0] == "major" and "acceptance drift: done task #1" in row[1] and "role revoked" in row[1]
