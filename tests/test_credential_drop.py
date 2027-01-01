"""Credential material must be a DROP signal, never a PROMOTION signal.

Context (2026-08-14 audit). `extract.FINDING_PATTERNS` carried a raw
credential shape (`ghp_[A-Za-z0-9]`). Because `classify_finding()` returns
`max(score, FINDING_BASE_SCORE)` = 0.85 against a `MINE_SCORE_THRESHOLD` of
0.50, a credential-bearing block was not merely retained — it was *guaranteed*
to clear the staging bar, then stored verbatim at `[:300]` into facts.db
(mode 0644, rclone'd to SeaweedFS by both gaius-session-stop and
gaius-nightly-sync). It was the one site in the corpus pipeline where a
credential shape made text *more* likely to be kept.

The pre-existing guard, `CREDENTIAL_PATTERNS`, is five literal `key=`
substrings and is applied on only two of the parser paths — not on either
`classify_finding()` site. So vendor-issued shapes (`ghp_`, `sk-ant-`,
`AKIA`, `hvs.`, `tskey-`) passed through untouched.

These tests pin BOTH halves:
  MUST_DROP  — credential *material* never reaches a mined section.
  MUST_KEEP  — prose *about* a leak is still promoted, and shape-identical
               non-secrets (git SHAs, image digests) are not destroyed. That
               false-positive direction is not hypothetical: the prior
               iteration of this regex ate full 40-char git SHAs, which are
               indistinguishable from a Forgejo PAT by shape alone.
"""
import base64
import json

import pytest

from gaius.extract import (
    FINDING_PATTERNS,
    RE_AWS_SECRET_ACCESS_KEY,
    RE_SECRET_PREFIX,
    classify_finding,
    has_credential,
)
from gaius.retire import _mine_session

PAD = " Recording the surrounding diagnosis so the block clears MINE_MIN_TEXT_LEN and would otherwise be staged as high signal for future sessions of every agent on this cluster."

# Credential MATERIAL — vendor-issued shapes that cannot be anything else.
#
# Every value here is fabricated. They are written as prefix + body rather than as
# one literal so that hosted secret scanners do not read the fixture as a live
# credential and block the push — the concatenation happens at compile time, so
# has_credential() sees exactly the same string either way. Keep new entries in
# this form; a single literal will get a push rejected.
MUST_DROP = [
    "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "gho_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    "github_pat_" + "11ABCDEFG0123456789_" + "a" * 50,
    "sk-ant-api03-" + "x9Y8z7W6v5U4t3S2r1Q0p9O8n7M6l5K4j3I2h1G0f9E8d7C6b5A4",
    "sk-" + "proj0123456789abcdefghijklmnopqrstuvwxyz0123",
    "xoxb-" + "1234567890-0987654321-AbCdEfGhIjKlMnOpQrSt",
    "AKIAIOSFODNN7EXAMPLE",
    "ASIA0123456789ABCDEF",
    "glpat-" + "xyz123ABC456def789",
    "hvs." + "CAESIJx9k2mQpR7tYvW1nB4sD6fG8hJ0kL2mN4pQ6rS8tU0v",
    "tskey-auth-" + "kFGiAS7CNTRL-2dpMswTvBqxfCA8xyz",
    "whsec_" + "0123456789abcdef0123456789abcdef",
    "sk_live_" + "0123456789abcdefghijklmn",
    "-----BEGIN OPENSSH PRIVATE KEY-----",
    "$ANSIBLE_VAULT;1.1;AES256",
    "eyJhbGciOiJSUzI1NiIsImtpZCI6IkFCQ0RFRkcifQ.eyJhdWQiOlsiazhzIl19abc",
    "https://hooks.slack.com/services/T00000000/B00000000/XXXXXXXXXXXXXXXX",
    "postgres://svcuser:hunter2correcthorse@db.example.com:5432/appdb",
    "AIzaSy" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7",
    "K10" + "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2",
    "k0orch_" + "Zq3-Lm8_Vb2nXc7Rt5Yw1Hk9Jd4Fg6Sa0Pe3Uo8Ii2T",
    # otlp/edge token as playbook 13 tells you to generate it (64 hex), and the
    # shortest one its assert admits (32 letters and digits).
    "k0otlp_" + "0123456789abcdef" * 4,
    "k0otlp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6",
    # AWS-style secret keys: no vendor prefix, so the NAME marks the value. The
    # same object telemetry masks with, in every form it masks.
    "aws_secret_access_key=" + "FAKEfake" * 5,
    "AWS_SECRET_ACCESS_KEY: " + "FAKEfake" * 5,
    "export MINIO_SECRET_ACCESS_KEY='" + "FAKEfake" * 5 + "'",
    '{"secretAccessKey": "' + "FAKEfake" * 5 + '"}',
    "aws configure set aws_secret_access_key " + "FAKEfake" * 5,
    "rclone lsd r2: --s3-secret-access-key " + "FAKEfake" * 5,
    "--secret-access-key " + "FAKEfake" * 5,
]

# Prose ABOUT a leak (the valuable lesson) and shape-alikes that are NOT secrets.
MUST_KEEP = [
    "The vault password was exposed in kubectl describe on the finint pod, which is how we found it.",
    "Root cause: the forgejo token was visible in kubectl describe because it sat in plaintext in pod args.",
    "We rotated the credential and revoked the old one after the incident review.",
    # 40-char git SHA — shape-identical to a Forgejo PAT.
    "The regression landed in commit 7d8e096cb4dda1f2e3b5c6a7980d1e2f3a4b5c6d and was reverted.",
    # sha256 image digest.
    "Pinned the image to sha256:e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855 to stop the roll.",
    # A UUID.
    "Session 04468458-95cc-41f2-ba1b-463256f24c11 showed the CronJob pod answering as a live endpoint.",
    # The orchestrator key prefix named in prose, with no key body after it.
    "Rotated AGENTS_API_KEY to the k0orch_ prefix so the scrubber can see it (k0orch_rotation_runbook).",
    # Near-miss: the otlp/edge prefix with a 31-character tail, one short of the
    # 32 that playbook 13 requires, so no token it accepts looks like this.
    "k0otlp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p",
    # The prefix in prose, and a snake_case name past 32 characters: the token
    # alphabet is letters and digits only, so an underscore ends the match. Split
    # so the name does not read as a token to the collector-shape push scan.
    "Every otlp/edge token carries the k0otlp_ prefix (see k0otlp_"
    + "edge_door_rotation_runbook_step_four).",
    # Ids whose word ends in "sk-" (concord 5368d5cb): the tail after it is 20+
    # key-alphabet characters, so an `sk-` prefix with no left edge read each one
    # as an OpenAI/Anthropic key. The disk- slug is a real memory-file name.
    "Claimed task-" + "20261012-build-boundary-fix in concord before the spawn.",
    "See troubleshooting/usb-disk-" + "reenumerates-stale-mount-kills-technitium.md first.",
    "Filed under risk-" + "register-2026-10-12-quarterly-review for J.",
    # AWS secret-key NAMES with no value: prose, a grep, a *_FILE path, a flag
    # that reads stdin, and a value telemetry already masked.
    "Rotated the AWS_SECRET_ACCESS_KEY after it was visible in kubectl describe on the runner.",
    "grep -rn aws_secret_access_key inventory/ found it in two group_vars files.",
    "The pod reads AWS_SECRET_ACCESS_KEY_FILE=/run/secrets/r2 instead of an env value.",
    "gh secret set AWS_SECRET_ACCESS_KEY --repo example/widget reads the value from stdin.",
    "The stored row reads AWS_SECRET_ACCESS_KEY=[REDACTED], as it should.",
]

# `sk-` keys in every place one is written. "@KEY@" stands for the key. The last
# six put a letter or digit right before "sk", but that character ends an
# escape, so the key still starts there.
SK_KEYS = [
    "sk-ant-api03-" + "FAKEfake" * 4,
    "sk-proj-" + "FAKEfake" * 4,
    "sk-" + "FAKEfake" * 4,
]
SK_CONTEXTS = [
    "@KEY@",
    "first line\n@KEY@",
    "OPENAI_API_KEY=@KEY@",
    "x-api-key:@KEY@",
    "export KEY='@KEY@'",
    'KEY="@KEY@"',
    "the key is @KEY@ here",
    "Authorization: Bearer @KEY@",
    "client(@KEY@)",
    '{"api_key": "@KEY@"}',
    '{"command":"cat <<EOF\\n@KEY@\\nEOF"}',          # JSON-escaped newline
    '{"out":"a\\t@KEY@"}',                            # JSON-escaped tab
    '{"out":"\\u00a0@KEY@"}',                         # JSON \u escape
    "curl -H Authorization:Bearer%20@KEY@",           # URL-encoded space
    "https://x/?q=key%3D@KEY@",                       # URL-encoded =
    "\x1b[01;31m\x1b[K@KEY@\x1b[m\x1b[K",             # grep --color output
]
# Every (key, context) pair, built in one place so the scrub tests use the same set.
SK_CASES = [ctx.replace("@KEY@", key) for key in SK_KEYS for ctx in SK_CONTEXTS]


@pytest.mark.parametrize("secret", MUST_DROP)
def test_has_credential_catches_material(secret):
    assert has_credential(secret + PAD) is True, f"missed credential shape: {secret[:12]}…"


@pytest.mark.parametrize("prose", MUST_KEEP)
def test_has_credential_spares_prose_and_shape_alikes(prose):
    assert has_credential(prose) is False, f"false positive on: {prose[:60]}…"


def test_has_credential_drops_on_telemetrys_aws_secret_pattern():
    """One object, not two copies: the redactor and the corpus filter cannot drift."""
    from gaius import telemetry
    assert any(p is RE_AWS_SECRET_ACCESS_KEY for p in telemetry._REDACT_PATTERNS)


@pytest.mark.parametrize("text", SK_CASES)
def test_sk_key_matches_wherever_a_key_starts(text):
    assert RE_SECRET_PREFIX.search(text), f"missed sk- key in: {text[:24]!r}…"
    assert has_credential(text) is True


def test_finding_patterns_carry_no_credential_shape():
    """No FINDING_PATTERNS entry may match raw credential material.

    The whole defect was a *shape* living in a promotion list. Prose
    descriptors ('exposed in', 'plaintext in pod args') are the valuable
    finding and stay; they carry no material.
    """
    probe = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    import re
    offenders = [p for p in FINDING_PATTERNS if re.search(p, probe, re.IGNORECASE)]
    assert offenders == [], f"credential shape still promotes: {offenders}"


def test_classify_finding_does_not_promote_credential_material():
    text = "upload rejected, used token ghp_A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8" + PAD
    etype, score = classify_finding(text, "assistant_reasoning", 0.30)
    assert etype != "finding", "credential material was upgraded to a finding"
    assert score < 0.85, f"credential material boosted to {score}"


def test_classify_finding_still_promotes_leak_prose():
    """Guard the other direction: the lesson must survive the fix."""
    text = "The forgejo token was visible in kubectl describe" + PAD
    etype, score = classify_finding(text, "assistant_reasoning", 0.30)
    assert etype == "finding"
    assert score >= 0.85


def _session(tmp_path, blocks, kind="assistant", name="sess"):
    """Build a session JSONL exercising ONE of _mine_session's three intake paths.

    All three feed `sections`, but only the assistant path is scored — so a
    guard placed solely at the classify_finding() call site would leave the
    other two wide open. tool_result is the highest-risk of the three: error
    output is exactly where a rejected-auth traceback pastes a live token.
    """
    p = tmp_path / f"{name}.jsonl"
    with open(p, "w") as fh:
        fh.write(json.dumps({
            "type": "user",
            "message": {"content": [{"type": "text",
                                     "text": "Investigate the failing upload on the runner please."}]},
        }) + "\n")
        # Keep a clean high-signal block so the session always clears the
        # "insufficient signal -> return None" bar; otherwise a passing test
        # could pass merely because nothing staged at all.
        fh.write(json.dumps({
            "type": "assistant",
            "message": {"content": [{"type": "text", "text":
                "Root cause: the deploy failed because the manifest pinned the wrong tag." + PAD}]},
        }) + "\n")
        for b in blocks:
            if kind == "assistant":
                e = {"type": "assistant",
                     "message": {"content": [{"type": "text", "text": b}]}}
            elif kind == "tool_result":
                e = {"type": "tool_result", "content": b}
            else:
                e = {"type": "user",
                     "message": {"content": [{"type": "text", "text": b}]}}
            fh.write(json.dumps(e) + "\n")
    return p


@pytest.mark.parametrize("secret", MUST_DROP)
def test_mine_session_never_stages_credential_material(tmp_path, secret):
    """End-to-end: the material must not survive into any mined section."""
    block = f"The runner failed with an error. The token in play was {secret} and that is what broke it.{PAD}"
    sections = _mine_session(_session(tmp_path, [block]))
    blob = "" if sections is None else "\n".join(str(v) for v in sections.values())
    assert secret not in blob, f"credential material staged verbatim: {secret[:12]}…"


@pytest.mark.parametrize("kind", ["assistant", "tool_result", "user"])
def test_all_three_intake_paths_reject_credentials(tmp_path, kind):
    """_mine_session has three routes into sections; all three must be guarded.

    Only the assistant route is scored, so a guard at the classify_finding()
    call site alone is a partial control. tool_result carries error output —
    the likeliest carrier of a real pasted token.
    """
    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    block = (f"Traceback (most recent call last): RuntimeError: upload rejected, "
             f"the token used was {secret} and the push failed.{PAD}")
    sections = _mine_session(_session(tmp_path, [block], kind=kind, name=f"s_{kind}"))
    blob = "" if sections is None else "\n".join(str(v) for v in sections.values())
    assert secret not in blob, f"{kind} path staged credential material verbatim"


def _archive_capture(tmp_path, monkeypatch, content, **kwargs):
    """Run archive_session with rclone stubbed; return (result, uploaded_bytes)."""
    import subprocess as _sp
    from gaius import _core, retire

    monkeypatch.setattr(_core, "_gaius_cfg", {"s3": {"remote": "stub", "prefix": "sessions"}})
    monkeypatch.setattr(_core, "PROJECT_DIR", tmp_path)
    src = tmp_path / "session.jsonl"
    src.write_text(content)

    seen = {}

    def fake_run(cmd, **kw):
        # cmd = [rclone, copyto, <upload_path>, <target>, ...]
        seen["bytes"] = open(cmd[2]).read()
        return _sp.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(retire.subprocess, "run", fake_run)
    result = retire.archive_session(src, **kwargs)
    return result, seen.get("bytes", "")


@pytest.mark.parametrize("secret", MUST_DROP[:8])
def test_archive_session_scrubs_before_upload(tmp_path, monkeypatch, secret):
    """The third S3 egress path must not ship credential material either."""
    body = json.dumps({"type": "assistant", "text": f"token {secret} failed"}) + "\n"
    result, uploaded = _archive_capture(tmp_path, monkeypatch, body)
    assert result is not None, "archive unexpectedly aborted"
    assert secret not in uploaded, "archive_session uploaded credential material"


def test_archive_session_scrubs_even_without_bloat_strip(tmp_path, monkeypatch):
    """Scrub is unconditional: callers disable strip for SIZE, not for safety."""
    secret = "sk-ant-api03-" + "x9Y8z7W6v5U4t3S2r1Q0p9O8n7M6l5K4j3I2h1G0f9E8d7C6b5A4"
    body = json.dumps({"type": "assistant", "text": f"key {secret} here"}) + "\n"
    _, uploaded = _archive_capture(tmp_path, monkeypatch, body, strip_before_archive=False)
    assert secret not in uploaded


def test_archive_session_fails_closed_not_raw(tmp_path, monkeypatch):
    """On a scrub/strip exception it must ABORT, never fall back to raw.

    The pre-2026-08-14 code printed 'Bloat strip failed, archiving raw' and
    uploaded the untouched original — a documented path for shipping
    credentials to S3. Regression guard for exactly that fallback.
    """
    from gaius import retire

    secret = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"
    # A clean record comes first. Since drop-whole (Q1(a), 2026-10-07) a
    # credential record is tombstoned without ever reaching strip_bloat, so it
    # takes a clean one to make the strip raise. The credential record stays
    # in the file, so a raw fallback would still show up as the secret uploaded.
    body = (json.dumps({"type": "assistant", "text": "clean record, strip runs here"}) + "\n"
            + json.dumps({"type": "assistant", "text": f"token {secret}"}) + "\n")
    monkeypatch.setattr(retire, "strip_bloat",
                        lambda e: (_ for _ in ()).throw(RuntimeError("boom")))
    result, uploaded = _archive_capture(tmp_path, monkeypatch, body)
    assert result is None, "archive_session returned a target despite a failed scrub"
    assert uploaded == "", "archive_session uploaded something after a failed scrub"


def test_mine_session_still_stages_the_lesson(tmp_path):
    """The fix must not gut mining: a real finding with no material still stages."""
    block = ("Root cause: the deploy failed because the credential was visible in "
             "kubectl describe, which is a plaintext in pod args problem." + PAD)
    sections = _mine_session(_session(tmp_path, [block]))
    assert sections is not None, "mining returned nothing for a legitimate finding"
    blob = "\n".join(str(v) for v in sections.values())
    assert "kubectl describe" in blob


# ── a password, key or header named with its value ────────────────────────────

_X = "x7Kp2" + "Qw9Zr4Lm8"      # invented; in two parts, so that no scanner takes this file for a leak


@pytest.mark.parametrize("text", [
    f"the password: {_X} was set today",
    f"Password: `{_X}`",
    f'{{"password": "{_X}"}}',
    f"the unit has DB_PASSWORD={_X} in it",
    f"PASSWORD='{_X}'",
    f"run it with --password {_X} now",
    f"run it with --db-password {_X} now",
    f"API_KEY={_X}{_X}",
    f"X-API-Key: {_X}",
    f"Authorization: Bearer {_X}{_X}",
    f"authorization: bearer {_X}{_X}",
    f"curl -s -u admin:{_X} https://host/metrics",
    f"curl --user 'admin:{_X}' https://host/metrics",
])
def test_a_secret_named_with_its_value_is_rejected(text):
    assert has_credential(text)


@pytest.mark.parametrize("text", [
    "the password: it was visible in the process list",
    "password: required, at least 12 characters",
    "Password: [REDACTED]",
    "DB_PASSWORD=$DB_PASSWORD_V2",
    "DB_PASSWORD=${PASS1}",
    "PASSWORD=<your-password-1>",
    "the --password flag was removed in v2",
    "--password $PASS1",
    "API_KEY=/run/secrets/key1",
    "api_key: rotated on 2026-12-08",
    "Authorization: Bearer $TOKEN_1234567890123",
    "a bearer token was printed 3 times",
    "curl -u $USER1:$PASS1 https://host",
    "curl -u admin https://host:8443/path1",
    "password_hash: 5f4dcc3b5aa765",
])
def test_talk_about_a_secret_without_its_value_is_kept(text):
    assert not has_credential(text)


# ── a sign request of tessera is no credential, whatever else is base64 JSON is ──

def _blob(**more):
    request = {"fence": "build", "repo": "/work/app", "req": "G-REQ-20261229-010203-abc123", "rp_id": "sign.example",
               "ttl_hours": 72.0, "units": ["U1", "U2"], **more}
    return base64.urlsafe_b64encode(json.dumps({k: v for k, v in request.items() if v is not None}).encode()).decode()


_TUNNEL = base64.b64encode(json.dumps({"a": "f" * 32, "t": "11111111-2222-3333-4444-555555555555", "s": "Q" * 48}).encode()).decode()


@pytest.mark.parametrize("text", [
    "approve it at https://sign.example/grant#" + "c" * 43 + "." + _blob() + "\nthen run the mint",
    "approve it at https://sign.example/grant#" + "c" * 43 + "." + _blob().rstrip("=") + ".",
    f"`{_blob(units=['???>>>~~~'])}`",         # with - or _ in it
    _blob(renewals=2),
    _blob(fence=None, units=None),              # `req` and `rp_id` are enough
])
def test_a_sign_request_is_no_credential(text):
    assert not has_credential(text)


@pytest.mark.parametrize("text", [
    _blob(signature="x"),
    *(_blob(renewals=wrong) for wrong in (True, False, 2.0, "2", [2], {"n": 2})),
    _blob(renewals=2, signature="x"),
    _blob(req=None),
    _blob(rp_id=None),
    _blob(units=["ghp_" + "a1B2" * 9]),         # a key inside the request
    _TUNNEL,
    _blob() + "." + "s" * 43,                   # the middle or the head of a signed token
    "eyJ" + "h" * 30 + "." + _blob(),
    "Authorization: Bearer " + _blob(),
    f"{_blob()} and {_TUNNEL}",
    f"{_blob()} and the token ghp_" + "a1B2" * 9,
    f"{_blob()} and the password: {_X}",
], ids=range(18))
def test_what_only_looks_like_a_sign_request_or_stands_next_to_one_is_dropped(text):
    assert has_credential(text)


def test_the_named_shapes_stay_linear():
    import time
    for text in ("password:" * 12_000, "--a-" * 25_000 + "password ", "curl " * 20_000, "bearer " + "a" * 100_000,
                 "password: " + "a" * 100_000, "eyJ" * 40_000 + ".a", "eyJ" + "a" * 100_000 + ".a", "curl -u " + "a" * 100_000, "curl -u a:" * 10_000):
        start = time.perf_counter()
        has_credential(text)
        assert time.perf_counter() - start < 1, text[:20]
