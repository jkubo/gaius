"""Typed acceptance checks that run where the task board cannot look.

A pool task's done check decides "done", not the session's say-so: `gaius concord task done`
runs the check on this host and refuses unless it passes, and `gaius concord task verify`
re-runs recent ones to catch drift. The board itself evaluates pr_merged and http checks; it
cannot reach a cloud IAM policy or a cluster, so those run here.

Each check is fixed code over a fixed argv, never a shell string, and every argument is
validated before anything runs, so a stored spec cannot become a command. Evidence never
carries a secret value: the k8s check reads key NAMES only.
"""
import json
import re
import subprocess
import urllib.error
import urllib.request

CHECK_TIMEOUT_SEC = 30
PREDICATE_PREFIX = "concord-check:"   # how a local check rides the board's predicate kind

PASS, FAIL, INCONCLUSIVE = "pass", "fail", "inconclusive"


class CheckError(ValueError):
    """A check spec that is malformed or carries an argument outside its grammar."""


_GCP_PROJECT = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_IAM_MEMBER = re.compile(
    r"^(user|serviceAccount|group|domain|principal|principalSet):[A-Za-z0-9@._:/+=-]{1,320}$")
_IAM_ROLE = re.compile(
    r"^(roles/[A-Za-z0-9_.]{1,100}"
    r"|projects/[a-z][a-z0-9-]{4,28}[a-z0-9]/roles/[A-Za-z0-9_.]{1,100}"
    r"|organizations/[0-9]{1,20}/roles/[A-Za-z0-9_.]{1,100})$")
_K8S_NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")
_SECRET_KEY = re.compile(r"^[-._a-zA-Z0-9]{1,253}$")


def _need(cond, msg):
    if not cond:
        raise CheckError(msg)


def validate(spec):
    """The spec, checked against its kind's grammar. Raises CheckError."""
    _need(isinstance(spec, dict), "a check spec is an object")
    kind = spec.get("check")
    if kind == "iam-binding":
        _need(set(spec) == {"check", "project", "member", "role"},
              "iam-binding takes project, member and role")
        _need(_GCP_PROJECT.match(str(spec["project"])), f"bad GCP project id {spec['project']!r}")
        _need(_IAM_MEMBER.match(str(spec["member"])),
              f"bad IAM member {spec['member']!r} (want user:… / serviceAccount:… / group:…)")
        _need(_IAM_ROLE.match(str(spec["role"])), f"bad IAM role {spec['role']!r}")
    elif kind == "k8s-secret-synced":
        _need(set(spec) == {"check", "namespace", "name", "keys"},
              "k8s-secret-synced takes namespace, name and keys")
        _need(_K8S_NAME.match(str(spec["namespace"])), f"bad namespace {spec['namespace']!r}")
        _need(_K8S_NAME.match(str(spec["name"])), f"bad ExternalSecret name {spec['name']!r}")
        _need(isinstance(spec["keys"], list) and all(
            isinstance(k, str) and _SECRET_KEY.match(k) for k in spec["keys"]),
            "keys must be Secret key names")
    elif kind == "http":
        _need(set(spec) <= {"check", "url", "status", "contains"} and "url" in spec,
              "http takes url, and optionally status and contains")
        _need(str(spec["url"]).startswith(("https://", "http://")), "http needs an http(s) url")
        st = spec.get("status", 0)
        _need(isinstance(st, int) and (st == 0 or 100 <= st <= 599), "http status out of range")
        _need(isinstance(spec.get("contains", ""), str), "contains is a string")
    else:
        raise CheckError(f"unknown check {kind!r}")
    return spec


def iam_binding(project, member, role):
    return validate({"check": "iam-binding", "project": project, "member": member, "role": role})


def k8s_secret_synced(ref, keys=()):
    ns, sep, name = str(ref).partition("/")
    _need(sep and ns and name, "--accept-k8s-secret wants NAMESPACE/NAME")
    return validate({"check": "k8s-secret-synced", "namespace": ns, "name": name,
                     "keys": list(keys or [])})


def http(url, status=0, contains=""):
    spec = {"check": "http", "url": url}
    if status:
        spec["status"] = status
    if contains:
        spec["contains"] = contains
    return validate(spec)


def to_predicate(spec):
    """The board's predicate string for a local check (the board stores it, never runs it)."""
    return PREDICATE_PREFIX + json.dumps(validate(spec), sort_keys=True, separators=(",", ":"))


def describe(spec):
    k = spec.get("check")
    if k == "iam-binding":
        return f"iam-binding {spec['project']} {spec['member']} {spec['role']}"
    if k == "k8s-secret-synced":
        keys = f" keys={','.join(spec['keys'])}" if spec["keys"] else ""
        return f"k8s-secret-synced {spec['namespace']}/{spec['name']}{keys}"
    if k == "http":
        extra = (f" status={spec['status']}" if spec.get("status") else "") + (
            " contains=…" if spec.get("contains") else "")
        return f"http {spec['url']}{extra}"
    return str(k)


def _sh(argv):
    """(rc, stdout, stderr) of argv; rc 127 when the tool is missing, 124 on timeout."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=CHECK_TIMEOUT_SEC)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]}: timed out after {CHECK_TIMEOUT_SEC}s"


def _first_line(text):
    return next((ln.strip() for ln in str(text).splitlines() if ln.strip()), "")[:200]


def _run_iam(spec, sh):
    rc, out, err = sh(["gcloud", "projects", "get-iam-policy", spec["project"], "--format=json"])
    if rc != 0:
        return INCONCLUSIVE, f"gcloud get-iam-policy {spec['project']}: {_first_line(err) or f'rc {rc}'}"
    try:
        bindings = json.loads(out).get("bindings") or []
    except (ValueError, AttributeError):
        return INCONCLUSIVE, "gcloud returned no policy JSON"
    held = sorted({b.get("role", "") for b in bindings if spec["member"] in (b.get("members") or [])})
    for b in bindings:
        if b.get("role") == spec["role"] and spec["member"] in (b.get("members") or []):
            cond = b.get("condition") or {}
            note = f" (conditional: {cond.get('title') or cond.get('expression', '')[:60]})" if cond else ""
            return PASS, f"{spec['project']}: {spec['member']} has {spec['role']}{note}"
    return FAIL, (f"{spec['project']}: {spec['member']} lacks {spec['role']}"
                  f" (holds: {', '.join(held) or 'nothing'})")


def _run_k8s_secret(spec, sh):
    ns, name = spec["namespace"], spec["name"]
    rc, out, err = sh(["kubectl", "-n", ns, "get", "externalsecret", name, "-o", "json"])
    if rc != 0:
        if "NotFound" in err or "not found" in err:
            return FAIL, f"externalsecret {ns}/{name} not found"
        return INCONCLUSIVE, f"kubectl get externalsecret {ns}/{name}: {_first_line(err) or f'rc {rc}'}"
    try:
        es = json.loads(out)
    except ValueError:
        return INCONCLUSIVE, "kubectl returned no JSON"
    ready = next((c for c in (es.get("status") or {}).get("conditions") or []
                  if c.get("type") == "Ready"), None)
    if not ready or ready.get("status") != "True":
        why = f"{ready.get('reason', '')}: {ready.get('message', '')[:120]}" if ready else "no Ready condition"
        return FAIL, f"externalsecret {ns}/{name} not synced ({why})"
    if not spec["keys"]:
        return PASS, f"externalsecret {ns}/{name} Ready ({ready.get('reason', '')})"
    target = ((es.get("spec") or {}).get("target") or {}).get("name") or name
    rc, out, err = sh(["kubectl", "-n", ns, "get", "secret", target, "-o", "json"])
    if rc != 0:
        return INCONCLUSIVE, f"kubectl get secret {ns}/{target}: {_first_line(err) or f'rc {rc}'}"
    try:
        have = set((json.loads(out).get("data") or {}).keys())   # names only, never values
    except ValueError:
        return INCONCLUSIVE, "kubectl returned no JSON for the Secret"
    missing = [k for k in spec["keys"] if k not in have]
    if missing:
        return FAIL, f"secret {ns}/{target} synced but missing keys: {', '.join(missing)}"
    return PASS, f"externalsecret {ns}/{name} Ready; secret {target} has {', '.join(spec['keys'])}"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):   # same as the board: a redirect is the answer
        return None


def _run_http(spec, opener=None):
    want = spec.get("status") or 200
    opener = opener or urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(spec["url"], headers={"User-Agent": "gaius-concord-check"})
    try:
        resp = opener.open(req, timeout=CHECK_TIMEOUT_SEC)
        code, body = resp.status, resp.read(1 << 20)
    except urllib.error.HTTPError as e:
        code, body = e.code, b""
    except (urllib.error.URLError, OSError) as e:
        return FAIL, f"GET {spec['url']}: {getattr(e, 'reason', e)}"
    if code != want:
        return FAIL, f"GET {spec['url']}: status {code}, want {want}"
    if spec.get("contains") and spec["contains"].encode() not in body:
        return FAIL, f"GET {spec['url']}: {code}, marker not in first 1 MiB"
    return PASS, f"GET {spec['url']}: {code}" + (", marker present" if spec.get("contains") else "")


def run(spec, sh=None, opener=None):
    """(verdict, evidence) for spec: pass, fail, or inconclusive (could not evaluate)."""
    try:
        spec = validate(spec)
    except CheckError as e:
        return INCONCLUSIVE, f"invalid check: {e}"
    sh = sh or _sh
    if spec["check"] == "iam-binding":
        return _run_iam(spec, sh)
    if spec["check"] == "k8s-secret-synced":
        return _run_k8s_secret(spec, sh)
    return _run_http(spec, opener)
