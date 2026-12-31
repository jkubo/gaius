"""tool_events capture — args hashing, redaction, fail-open, CLI entry.

Covers the tool_events table (2026-07-31 agent-observability §2.1): canonical-
JSON hashing, credential redaction BEFORE storage, the fail-open contract, and
the `python3 -m gaius.telemetry tool-event` entry the gaius-observe hook calls.
All tests use a tmp DB via monkeypatched _DB_PATH or the GAIUS_TELEMETRY_DB
env override — the real ~/.gaius/telemetry.db is never touched.
"""
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
import time

import pytest

from gaius import extract
from gaius import telemetry as t

FAKE_GH = "ghp_FAKE123abcdefghijklmnopqrstuv0123"
FAKE_ANT = "sk-ant-FAKEapi03-abcdefghijklmnop"


def _fresh(tmp_path, monkeypatch):
    """Point telemetry at a tmp DB and drop the cached module connection."""
    monkeypatch.setattr(t, "_DB_PATH", tmp_path / "telemetry.db")
    monkeypatch.setattr(t, "_conn", None)


def _rows(tmp_path):
    c = sqlite3.connect(str(tmp_path / "telemetry.db"))
    c.row_factory = sqlite3.Row
    return [dict(r) for r in c.execute("SELECT * FROM tool_events ORDER BY id")]


def test_prompt_summary_excludes_startup_from_counts_and_averages(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    monkeypatch.setattr(t, "_SPOOL_PATH", tmp_path / "empty-spool")
    t.log_prompt_event("s", "", 0, 0, 0, budget=1, tokens_used=6000)
    t.log_prompt_event("s", "", 0, 0, 0, budget=1, skip_reason="no_match")
    assert t.get_summary()["prompts"]["total"] == 0
    # A plugin startup uses the normal query budget. Missing child links
    # must not suppress every real query via SQL's NULL semantics.
    monkeypatch.setenv("GAIUS_TELEMETRY_DB", str(t._DB_PATH))
    from gaius import hook_observer
    hook_observer.begin("SessionStart", "codex")
    for outcome in (None, "no_match"):
        attempt = hook_observer.begin("SessionStart", "claude")
        monkeypatch.setenv("GAIUS_DELIVERY_ID", attempt)
        t.log_prompt_event("s", "", 0, 0, 0, budget=2000, skip_reason=outcome)
    assert t.get_summary()["prompts"]["total"] == 0
    monkeypatch.setenv("GAIUS_DELIVERY_ID", hook_observer.begin("UserPromptSubmit", "codex"))
    t.log_prompt_event("s", "a", 25, 6, 4, budget=200, tokens_used=100, entries_injected=2)
    monkeypatch.delenv("GAIUS_DELIVERY_ID")
    t.log_prompt_event("s", "b", 22, 4, 3, budget=1, skip_reason="no_match")
    prompts = t.get_summary()["prompts"]
    assert prompts == {
        "total": 2, "injected": 1, "skip_breakdown": {"no_match": 1},
        "avg_terms_filtered": 4.0, "avg_entries_injected": 2.0,
        "avg_tokens_used": 100, "avg_budget": 200, "utilization_pct": 50.0,
    }


# ── table + insert ───────────────────────────────────────────────────────────
def test_tool_event_row_lands(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    tool_input = {"command": "ls -la /tmp"}
    t.log_tool_event("sess-1", "Bash", tool_input,
                     source="hook", event="pre", project="abc123def456")
    rows = _rows(tmp_path)
    assert len(rows) == 1
    r = rows[0]
    assert r["session_id"] == "sess-1"
    assert r["tool_name"] == "Bash"
    assert r["source"] == "hook"
    assert r["event"] == "pre"
    assert r["project"] == "abc123def456"
    assert r["ts"] > 0
    canonical = json.dumps(tool_input, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False, default=str)
    assert r["args_sha256"] == hashlib.sha256(canonical.encode()).hexdigest()
    assert "ls -la /tmp" in r["args_redacted"]


def test_hash_is_key_order_independent():
    a = {"b": 2, "a": 1, "nested": {"y": 2, "x": 1}}
    b = {"nested": {"x": 1, "y": 2}, "a": 1, "b": 2}
    assert t.hash_args(a) == t.hash_args(b)
    assert t.hash_args(a) != t.hash_args({"a": 1})


# ── redaction: patterns run BEFORE storage ───────────────────────────────────
def test_redaction_github_token_never_stored(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    t.log_tool_event("sess-2", "Bash", {"command": f"export GH_TOKEN={FAKE_GH}"})
    r = _rows(tmp_path)[0]
    assert FAKE_GH not in r["args_redacted"]
    assert "[REDACTED]" in r["args_redacted"]
    # hash is of the pre-redaction payload — still deterministic, still opaque
    assert FAKE_GH not in r["args_sha256"]


def test_redaction_known_secret_shapes():
    cases = [
        FAKE_ANT,
        "github_pat_11ABCDEFG0123456789abcdefgh",
        "xoxb-1234567890-abcdefghijk",
        "AKIAIOSFODNN7EXAMPLE",
        "tskey-auth-kFAKEfake12345",
        "eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJmYWtlIn0.c2lnbmF0dXJl",
        "Bearer abcdef0123456789abcdef",
    ]
    for secret in cases:
        out = t.redact_args({"command": f"curl -H 'X: {secret}' https://x"})
        assert secret not in out, f"unredacted: {secret[:12]}…"
        assert "[REDACTED]" in out


def test_redaction_estate_prefix_shapes(tmp_path, monkeypatch):
    """extract.RE_SECRET_PREFIX shapes that _REDACT_PATTERNS alone let through.

    Fakes are built at runtime so no token-shaped literal sits in the source.
    """
    _fresh(tmp_path, monkeypatch)
    cases = ["k0orch_" + "A" * 40, "k0otlp_" + "B" * 32, "xai-" + "C" * 20]
    for secret in cases:
        assert extract.RE_SECRET_PREFIX.search(secret), "fixture misses the matcher"
        tool_input = {"command": f"curl -H 'X: {secret}' https://x"}
        out = t.redact_args(tool_input)
        assert secret not in out, f"unredacted: {secret[:7]}…"
        assert "[REDACTED]" in out
        t.log_tool_event("sess-prefix", "Bash", tool_input)
    rows = _rows(tmp_path)
    assert len(rows) == len(cases)
    for r, secret in zip(rows, cases):
        assert secret not in r["args_redacted"]


def test_redaction_sk_keys_start_a_word_ids_keep(tmp_path, monkeypatch):
    """`sk-` is redacted where a key starts, never inside an id (concord 5368d5cb).

    task-, disk- and risk- end in "sk-", so ids after them came out as
    `ta[REDACTED]`. A key on a line of its own must still go: in the canonical
    JSON it follows the escape `\\n`, whose `n` is a letter, and the `\\bsk-`
    entry of _REDACT_PATTERNS finds no word boundary there.
    """
    _fresh(tmp_path, monkeypatch)
    keys = ["sk-ant-api03-" + "FAKEfake" * 4, "sk-proj-" + "FAKEfake" * 4,
            "sk-" + "FAKEfake" * 4]
    for key in keys:
        for cmd in (f"export OPENAI_API_KEY={key}",
                    f"cat > .env <<'EOF'\n{key}\nEOF",
                    f"curl -H 'x-api-key:{key}' https://x"):
            out = t.redact_args({"command": cmd})
            assert "FAKEfake" not in out, f"unredacted {key[:7]}… in {cmd[:12]!r}"
            assert "[REDACTED]" in out
    ids = ["task-" + "20261012-build-boundary-fix",
           "usb-disk-" + "reenumerates-stale-mount-kills-technitium",
           "risk-" + "register-2026-10-12-quarterly-review"]
    for word_id in ids:
        tool_input = {"command": f"gaius concord claim {word_id}"}
        assert word_id in t.redact_args(tool_input), f"id redacted: {word_id[:9]}…"
        t.log_tool_event("sess-ids", "Bash", tool_input)
    rows = _rows(tmp_path)
    assert [r["args_redacted"].count("[REDACTED]") for r in rows] == [0, 0, 0]


def test_redaction_leaves_plain_args_unchanged():
    tool_input = {"command": "ls -la /tmp", "file_path": "/etc/hosts"}
    canonical = json.dumps(tool_input, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False, default=str)
    assert t.redact_args(tool_input) == canonical


def test_redaction_private_key_block():
    key = "-----BEGIN OPENSSH PRIVATE KEY-----\nFAKEFAKEFAKE\n-----END OPENSSH PRIVATE KEY-----"
    out = t.redact_args({"content": key})
    assert "FAKEFAKEFAKE" not in out


def test_redaction_sensitive_key_names():
    out = t.redact_args({"api_key": "plainvalue123", "vault_pass": "hunter2hunter2",
                         "file_path": "/etc/hosts"})
    assert "plainvalue123" not in out
    assert "hunter2hunter2" not in out
    assert "/etc/hosts" in out          # non-sensitive values survive


def test_redaction_key_value_assignment():
    out = t.redact_args({"command": "mysql --password=supersecretpw1 -h db"})
    assert "supersecretpw1" not in out


def test_redaction_secret_access_key_in_free_text(tmp_path, monkeypatch):
    """`*_secret_access_key` values in free text go; the key name stays.

    `\\bsecret\\b` cannot match inside AWS_SECRET_ACCESS_KEY, so a Bash command
    or file body carrying one was stored verbatim. Only a dict KEY of that name
    was masked (by _SENSITIVE_KEY_RE). The fake is built at runtime so no
    key-shaped literal sits in the source.
    """
    _fresh(tmp_path, monkeypatch)
    fake = "FAKEfake" * 5
    cases = [
        ("export AWS_SECRET_ACCESS_KEY=" + fake + " && aws s3 ls",
         "AWS_SECRET_ACCESS_KEY=[REDACTED]"),
        ('export AWS_SECRET_ACCESS_KEY="' + fake + '"', "AWS_SECRET_ACCESS_KEY=[REDACTED]"),
        ('{"aws_secret_access_key": "' + fake + '"}', "aws_secret_access_key=[REDACTED]"),
        ("aws configure set aws_secret_access_key " + fake,
         "aws configure set aws_secret_access_key=[REDACTED]"),
        ("cat > .env <<'EOF'\nMINIO_SECRET_ACCESS_KEY=" + fake + "\nEOF",
         "MINIO_SECRET_ACCESS_KEY=[REDACTED]"),
        ("secretAccessKey: " + fake, "secretAccessKey=[REDACTED]"),
        ("rclone lsd r2: --s3-secret-access-key " + fake, "--s3-secret-access-key=[REDACTED]"),
    ]
    for cmd, kept in cases:
        out = t.redact_args({"command": cmd})
        assert fake not in out, f"unredacted in {cmd[:24]!r}"
        assert kept in out, f"key name lost: {out[:80]!r}"
    t.log_tool_event("sess-aws", "Bash", {"command": cases[0][0]})
    assert fake not in _rows(tmp_path)[0]["args_redacted"]


def test_redaction_secret_access_key_leaves_the_rest():
    """Already-masked values, AKIA ids, flags, prose and plain ids are left alone."""
    masked = {"aws_secret_access_key": "FAKEfake" * 5}
    assert t.redact_args(masked) == '{"aws_secret_access_key":"[REDACTED]"}'
    done = {"command": "export AWS_SECRET_ACCESS_KEY=[REDACTED]"}
    assert t.redact_args(done) == json.dumps(done, separators=(",", ":"))
    # access key ids are not secret-access-key names: the AKIA rule owns them
    out = t.redact_args({"command": "aws_access_key_id=" + "AKIA" + "IOSFODNN7EXAMPLE"})
    assert out == '{"command":"aws_access_key_id=[REDACTED]"}'
    for cmd in ("grep -rn AWS_SECRET_ACCESS_KEY -l inventory/",
                "echo the aws_secret_access_key rotation is due",
                "gh secret set AWS_SECRET_ACCESS_KEY --repo example/widget",
                "AWS_SECRET_ACCESS_KEY_FILE=/run/secrets/aws",
                "gaius concord claim task-" + "20261013-telemetry-aws",
                "ls /dev/disk-" + "by-uuid", "aws s3 ls s3://bucket/prefix"):
        tool_input = {"command": cmd}
        assert t.redact_args(tool_input) == json.dumps(tool_input, separators=(",", ":"))


def test_redaction_quoted_assignment_values(tmp_path, monkeypatch):
    """A quoted value goes whole, closing quote included; the key name stays.

    Canonical JSON writes every `"` in free text as `\\"`, and the bare value
    class stopped at its backslash, so `password="…"` in a command or
    `"api_key": "…"` in a written JSON file was stored verbatim, as was any
    quoted value with a space in it. Each case reads as the decoded command.
    """
    _fresh(tmp_path, monkeypatch)
    fake = "hunter2" + "Xq7vR2mL9p"
    cases = [
        ('password="' + fake + '"', "password=[REDACTED]"),
        ("token: '" + fake + "'", "token=[REDACTED]"),
        ("secret = '" + fake + "' && make", "secret=[REDACTED] && make"),
        ('{"api_key": "' + fake + '"}', '{"api_key=[REDACTED]}'),
        # one JSON level deeper: a JSON body inside a double-quoted shell string
        ('curl -d "{\\"apikey\\":\\"' + fake + '\\"}" https://x',
         'curl -d "{\\"apikey=[REDACTED]}" https://x'),
        ('PASSWORD="correct horse ' + fake + '"', "PASSWORD=[REDACTED]"),
        # a shell-escaped quote inside the value does not end it
        ('password="ab\\"' + fake + '" -v', "password=[REDACTED] -v"),
        # unterminated (a truncated paste): the bare form still takes the value
        ('client_secret: "' + fake, "client_secret=[REDACTED]"),
    ]
    for cmd, want in cases:
        out = t.redact_args({"command": cmd})
        assert fake not in out and "horse" not in out, f"unredacted in {cmd[:16]!r}"
        assert out == json.dumps({"command": want}, separators=(",", ":")), out
    t.log_tool_event("sess-quoted", "Bash", {"command": cases[0][0]})
    assert fake not in _rows(tmp_path)[0]["args_redacted"]


def test_redaction_quoted_assignment_leaves_the_rest():
    """Empty, short and already-masked quoted values stay; nothing is swallowed."""
    for cmd in ('password="" && echo "hello world"',
                "password='' && echo hi",
                'password="abc" && echo "hello world"',      # 3 chars: not the next string
                'password="[REDACTED]"',
                "token: '[REDACTED]'",
                'if token == "": return',
                "rotate the token: done; password = ok"):
        tool_input = {"command": cmd}
        assert t.redact_args(tool_input) == json.dumps(tool_input, separators=(",", ":"))
    fake = "hunter2" + "Xq7vR2mL9p"
    out = t.redact_args({"command": 'password="" && export TOKEN="' + fake + '"'})
    assert out == json.dumps({"command": 'password="" && export TOKEN=[REDACTED]'},
                             separators=(",", ":"))
    assert t.redact_args({"api_key": fake}) == '{"api_key":"[REDACTED]"}'


def test_redaction_quoted_assignment_stays_linear():
    """An unterminated quote rescans at most 200 characters, never to the end."""
    for text in ('token="' * 20_000, 'password="' + "a b " * 25_000,
                 "secret:'" + "\\" * 100_000):
        start = time.perf_counter()
        t.redact_args({"command": text})
        assert time.perf_counter() - start < 1.0


def test_redacted_summary_truncated():
    out = t.redact_args({"content": "x" * 10_000})
    assert t._REDACT_MAX < len(out) < t._REDACT_MAX + 100
    assert "chars]" in out


def test_call_row_keeps_the_long_command_and_result_row_does_not(tmp_path, monkeypatch):
    """At 600 characters 46% of a month's calls were cut, mid-script. The result row repeats the
    call's own arguments, so only the call row pays for the length."""
    _fresh(tmp_path, monkeypatch)
    for event in ("pre", "post", "fail"):
        t.log_tool_event("s", "Bash", {"command": "y" * 3000}, event=event, call_id="c")
    pre, post, fail = _rows(tmp_path)
    assert "chars]" not in pre["args_redacted"] and len(pre["args_redacted"]) > 3000
    assert len(post["args_redacted"]) < 700 and len(fail["args_redacted"]) < 700
    assert pre["args_sha256"] == post["args_sha256"] == fail["args_sha256"]


# ── fail-open contract ───────────────────────────────────────────────────────
def test_log_tool_event_fail_open(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)

    def _boom():
        raise RuntimeError("db down")

    monkeypatch.setattr(t, "_get_conn", _boom)
    # must not raise
    t.log_tool_event("sess-3", "Bash", {"command": "ls"})


def test_log_tool_event_unserializable_input(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    t.log_tool_event("sess-4", "Weird", {"blob": b"\x00\x01", "s": {1, 2}})
    assert len(_rows(tmp_path)) == 1   # default=str fallback, still logged


# ── before/after state capture (BA-1, 2026-08-13) ────────────────────────────
def test_state_and_result_hashes_land(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    t.log_tool_event("sess-ba", "Edit", {"file_path": "/x", "old_string": "a"},
                     event="post", state_sha256="deadbeef" * 8,
                     result_sha256="cafef00d" * 8)
    r = _rows(tmp_path)[0]
    assert r["state_sha256"] == "deadbeef" * 8
    assert r["result_sha256"] == "cafef00d" * 8


def test_state_fields_default_null(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    t.log_tool_event("sess-ba2", "Bash", {"command": "ls"})
    r = _rows(tmp_path)[0]
    assert r["state_sha256"] is None
    assert r["result_sha256"] is None


def test_migration_adds_columns_to_preexisting_db(tmp_path, monkeypatch):
    """A DB created before BA-1 (no state/result columns, existing rows) must
    gain the columns via ALTER TABLE and keep its rows — the real
    ~/.gaius/telemetry.db has 46k+ pre rows CREATE TABLE IF NOT EXISTS
    cannot touch."""
    db = tmp_path / "telemetry.db"
    c = sqlite3.connect(str(db))
    c.execute("""CREATE TABLE tool_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts REAL NOT NULL, session_id TEXT, tool_name TEXT,
        args_sha256 TEXT, args_redacted TEXT,
        source TEXT DEFAULT 'hook', event TEXT DEFAULT 'pre', project TEXT)""")
    c.execute("INSERT INTO tool_events (ts, session_id, tool_name) VALUES (1.0, 'old', 'Bash')")
    c.commit()
    c.close()
    _fresh(tmp_path, monkeypatch)
    t.log_tool_event("sess-mig", "Edit", {"file_path": "/y"},
                     event="post", state_sha256="abc123", result_sha256="def456")
    rows = _rows(tmp_path)
    assert len(rows) == 2                       # pre-existing row survives
    assert rows[0]["session_id"] == "old"
    assert rows[0]["state_sha256"] is None      # NULL = "not captured then"
    assert rows[1]["state_sha256"] == "abc123"
    assert rows[1]["result_sha256"] == "def456"


def test_failed_migration_degrades_to_legacy_insert(tmp_path, monkeypatch):
    """If the ALTERs never landed (locked/readonly DB at init), rows must still
    be logged with the legacy column list — NOT silently dropped for the life
    of the cached connection (the long-lived MCP server never re-inits)."""
    _fresh(tmp_path, monkeypatch)
    t.log_tool_event("warm", "Bash", {"command": "true"})   # init schema normally
    monkeypatch.setattr(t, "_BA1_COLS_OK", False)
    t.log_tool_event("degraded", "Edit", {"file_path": "/x"},
                     event="post", state_sha256="zz", result_sha256="yy",
                     call_id="toolu_x")
    rows = _rows(tmp_path)
    assert len(rows) == 2                       # the row landed anyway
    assert rows[1]["session_id"] == "degraded"
    assert rows[1]["state_sha256"] is None      # new fields dropped, row kept
    assert rows[1]["call_id"] is None


# ── CLI entry (what gaius-observe pipes into) ────────────────────────────────
def _run_cli(tmp_path, payload, args=("pre", "proj12345678"), extra_env=None):
    # The CLI also drains the enforcement spool: point it at scratch, or a test run would
    # move the operator's real spooled events into a throwaway DB.
    env = {**os.environ, "GAIUS_TELEMETRY_DB": str(tmp_path / "telemetry.db"),
           "GAIUS_ENFORCEMENT_SPOOL": str(tmp_path / "spool.jsonl")}
    env.pop("GAIUS_STATE_SHA256", None)   # isolate from any ambient hook env
    env.update(extra_env or {})
    return subprocess.run(
        [sys.executable, "-m", "gaius.telemetry", "tool-event", *args],
        input=json.dumps(payload).encode(), env=env,
        capture_output=True, timeout=30,
    )


def test_cli_claude_envelope(tmp_path):
    proc = _run_cli(tmp_path, {
        "session_id": "sess-cli", "cwd": "/tmp", "tool_name": "Bash",
        "tool_input": {"command": f"git push https://x:{FAKE_GH}@github.com/x/y"},
    })
    assert proc.returncode == 0
    assert proc.stdout == b"" and proc.stderr == b""   # silent — hook contract
    rows = _rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["session_id"] == "sess-cli"
    assert rows[0]["tool_name"] == "Bash"
    assert rows[0]["project"] == "proj12345678"
    assert FAKE_GH not in rows[0]["args_redacted"]


def test_cli_grok_envelope(tmp_path):
    proc = _run_cli(tmp_path, {
        "sessionId": "sess-grok", "cwd": "/tmp", "toolName": "run_terminal_command",
        "toolInput": {"command": "echo hi"},
    })
    assert proc.returncode == 0
    rows = _rows(tmp_path)
    assert rows[0]["session_id"] == "sess-grok"
    assert rows[0]["tool_name"] == "run_terminal_command"


def test_cli_pre_post_pair_share_args_hash(tmp_path):
    """The BA-1 join contract: a pre row and its post row carry the SAME
    args_sha256 (hash covers tool_input only — the post envelope's added
    tool_response must not perturb it), so (session_id, args_sha256) pairs
    before/after with no new plumbing."""
    tool_input = {"file_path": "/tmp/f.txt", "content": "hello"}
    pre_env = {"session_id": "sess-pair", "tool_name": "Write",
               "tool_input": tool_input, "tool_use_id": "toolu_pair1"}
    post_env = {**pre_env, "tool_response": {"success": True, "filePath": "/tmp/f.txt"}}
    assert _run_cli(tmp_path, pre_env, args=("pre", "p1")).returncode == 0
    assert _run_cli(tmp_path, post_env, args=("post", "p1"),
                    extra_env={"GAIUS_STATE_SHA256": "f" * 64}).returncode == 0
    rows = _rows(tmp_path)
    assert len(rows) == 2
    pre, post = rows
    assert (pre["event"], post["event"]) == ("pre", "post")
    assert pre["args_sha256"] == post["args_sha256"]        # the fallback join key
    assert pre["call_id"] == post["call_id"] == "toolu_pair1"   # the exact key
    assert post["result_sha256"] == t.hash_args({"success": True, "filePath": "/tmp/f.txt"})
    assert post["state_sha256"] == "f" * 64                 # from GAIUS_STATE_SHA256
    assert pre["result_sha256"] is None                     # no response pre-call


def test_cli_response_hashed_never_stored(tmp_path):
    """tool_response content must never land in the DB — only its sha256."""
    marker = "UNIQUE-RESPONSE-CONTENT-xyzzy"
    proc = _run_cli(tmp_path, {
        "session_id": "s", "tool_name": "Read",
        "tool_input": {"file_path": "/tmp/r"},
        "tool_response": {"output": marker},
    }, args=("post", "p2"))
    assert proc.returncode == 0
    r = _rows(tmp_path)[0]
    assert len(r["result_sha256"]) == 64
    dump = json.dumps(r)
    assert marker not in dump


@pytest.mark.parametrize("error, interrupted, want", [
    ("Exit code 2\nls: cannot access 'x'", False, ("exit", 2)),
    ("Exit code 137", True, ("interrupted", 137)),
    ("File does not exist.", False, ("tool_error", None)),
    ("make: *** boom\nExit code 3", False, ("tool_error", None)),   # printed by the program
    (None, False, ("tool_error", None)),
])
def test_classify_failure(error, interrupted, want):
    assert t.classify_failure(error, interrupted) == want


def test_cli_failure_keeps_the_code_and_never_the_text(tmp_path):
    """Claude Code sends a failed call to PostToolUseFailure only. Over 30 days, 631 failed
    commands left no result row at all while 37,240 of 37,241 good ones did."""
    marker = "UNIQUE-ERROR-CONTENT-xyzzy"
    proc = _run_cli(tmp_path, {
        "hook_event_name": "PostToolUseFailure", "session_id": "s", "tool_name": "Bash",
        "tool_input": {"command": "ls /nope"}, "tool_use_id": "toolu_f",
        "error": f"Exit code 2\n{marker}", "is_interrupt": False, "duration_ms": 5,
    }, args=("fail", "p"))
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"", b"")
    r = _rows(tmp_path)[0]
    assert (r["event"], r["call_id"], r["exit_code"], r["error_kind"]) == ("fail", "toolu_f", 2, "exit")
    assert marker not in json.dumps(r)


def test_cli_exit_code_comes_from_a_field_never_from_output(tmp_path):
    for i, response in enumerate(({"exitCode": 3}, {"stdout": "Exit code 9"}, {"exit_code": True})):
        _run_cli(tmp_path, {"session_id": "s", "tool_name": "x", "tool_input": {},
                            "tool_response": response}, args=("post", "p"))
    assert [r["exit_code"] for r in _rows(tmp_path)] == [3, None, None]


def test_cli_grok_camelcase_response(tmp_path):
    proc = _run_cli(tmp_path, {
        "sessionId": "sess-grok-post", "toolName": "edit_file",
        "toolInput": {"path": "/tmp/g"}, "toolResponse": {"ok": True},
    }, args=("post", "p3"))
    assert proc.returncode == 0
    r = _rows(tmp_path)[0]
    assert r["result_sha256"] == t.hash_args({"ok": True})


def test_cli_garbage_stdin_exits_zero(tmp_path):
    env = {**os.environ, "GAIUS_TELEMETRY_DB": str(tmp_path / "telemetry.db"),
           "GAIUS_ENFORCEMENT_SPOOL": str(tmp_path / "spool.jsonl")}
    proc = subprocess.run(
        [sys.executable, "-m", "gaius.telemetry", "tool-event", "pre"],
        input=b"not json at all {{{", env=env, capture_output=True, timeout=30,
    )
    assert proc.returncode == 0
    assert proc.stdout == b""


# ── enforcement spool (2026-10-06): the managed gates hand events over as data ────────
def _enf_rows(tmp_path):
    c = sqlite3.connect(str(tmp_path / "telemetry.db"))
    c.row_factory = sqlite3.Row
    return [dict(r) for r in c.execute("SELECT * FROM enforcement_events ORDER BY id")]


def _spool_line(**kw):
    rec = {"ts": 1759700000.5, "session_id": "s1", "command_hash": "abcd", "check_name":
           "force_push", "result": "block", "skill": "", "message": "BLOCKED: x"}
    rec.update(kw)
    return json.dumps(rec) + "\n"


def test_ingest_moves_lines_and_truncates(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    sp = tmp_path / "spool.jsonl"
    sp.write_text(_spool_line() + _spool_line(result="allow", message="", ts=2))
    assert t.ingest_enforcement_spool(sp) == 2
    rows = _enf_rows(tmp_path)
    assert [(r["check_name"], r["result"], r["ts"]) for r in rows] == [
        ("force_push", "block", 1759700000.5), ("force_push", "allow", 2.0)]
    assert rows[0]["message"] == "BLOCKED: x" and rows[0]["session_id"] == "s1"
    assert sp.read_text() == ""
    assert t.ingest_enforcement_spool(sp) == 0          # drained: nothing twice


def test_ingest_drops_malformed_lines(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    sp = tmp_path / "spool.jsonl"
    sp.write_text("not json\n[1,2]\n" + json.dumps({"ts": "soon"}) + "\n"
                  + json.dumps({"ts": True}) + "\n" + _spool_line(skill=None) + "{\"ts\": 3")
    assert t.ingest_enforcement_spool(sp) == 1
    (row,) = _enf_rows(tmp_path)
    assert row["skill"] == ""


def test_ingest_absent_spool_is_a_noop(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    assert t.ingest_enforcement_spool(tmp_path / "missing.jsonl") == 0


def test_ingest_never_follows_a_symlink(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    real = tmp_path / "elsewhere.jsonl"
    real.write_text(_spool_line())
    link = tmp_path / "spool.jsonl"
    link.symlink_to(real)
    assert t.ingest_enforcement_spool(link) == 0
    assert real.read_text() == _spool_line()             # untouched, not truncated


def test_ingest_puts_lines_back_when_the_insert_fails(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    sp = tmp_path / "spool.jsonl"
    sp.write_text(_spool_line())

    def boom():
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(t, "_get_conn", boom)
    assert t.ingest_enforcement_spool(sp) == 0
    assert sp.read_text() == _spool_line()               # retried on the next run


def test_cli_tool_event_drains_the_spool(tmp_path):
    (tmp_path / "spool.jsonl").write_text(_spool_line(check_name="cicd_gate"))
    proc = _run_cli(tmp_path, {"session_id": "s", "tool_name": "Bash",
                               "tool_input": {"command": "ls"}})
    assert proc.returncode == 0 and proc.stdout == b""
    assert [r["check_name"] for r in _enf_rows(tmp_path)] == ["cicd_gate"]
    assert (tmp_path / "spool.jsonl").read_text() == ""


def test_readers_drain_before_reading(tmp_path, monkeypatch):
    _fresh(tmp_path, monkeypatch)
    sp = tmp_path / "spool.jsonl"
    monkeypatch.setattr(t, "_SPOOL_PATH", sp)
    import time as _time
    sp.write_text(_spool_line(ts=_time.time()))
    assert [v["check_name"] for v in t.get_violations()] == ["force_push"]
    sp.write_text(_spool_line(ts=_time.time()))
    assert t.get_summary(hours=1)["enforcement"]["blocks"] == 2
