"""gaius releases: daily and weekly release notes built from merged work.

"Shipped" means merged to a repo's default branch. That is the one record every
agent writes the same way: interactive Claude, Grok and Codex sessions, headless
executors and humans all land work through a merge (rarely, a direct push). So
the notes are read from the forges, never from any one agent's session files,
and nothing an agent forgets to log can go missing from them.

Each entry carries a direct link to the PR (or commit), who wrote it (commit
authors plus ``Co-Authored-By`` trailers, mapped through ``identities``), the
PR's own opening paragraph as the summary, the functions it added, and a live
URL when the PR body names one on a configured ``live_hosts`` host.

A note is a pure function of merge history over a timezone-bounded window, so a
run the machine missed is rebuilt identically later (``daily --backfill N``).

Config lives next to the output, ``<memory dir>/releases/sources.json``::

    {
      "timezone": "Asia/Tokyo",
      "forges": [
        {"type": "forgejo", "url": "https://git.example", "token_env": "FORGEJO_TOKEN"},
        {"type": "github", "token_env": "GITHUB_TOKEN",
         "owners": ["my-org"], "upstream_authors": ["my-login"]}
      ],
      "identities": {"bot@example.com": "Claude", "name:jane": "Jane", "login:jane": "Jane"},
      "agents": ["Claude", "Grok", "Codex"],
      "identity_only": ["Jane"],
      "live_hosts": ["app\\\\.example\\\\.com"],
      "live": {"my-org/app": "https://app.example.com"},
      "skip_repos": [],
      "chat": {"webhook_env": "GAIUS_RELEASES_WEBHOOK"},
      "notes": {"link_template": "https://git.example/org/memory/src/branch/main/releases/{path}",
                "forge": "https://git.example", "repo": "org/memory", "ref": "main"}
    }

Output: ``releases/daily/YYYY-MM-DD.{md,json}`` and ``releases/weekly/YYYY-Www.{md,json}``.
"""

from __future__ import annotations

import argparse
import datetime as dt
import http.client
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover - py<3.9
    ZoneInfo = None


# ── model ────────────────────────────────────────────────────────────────────

@dataclass
class Change:
    forge: str
    repo: str
    title: str
    url: str
    merged_at: str                 # ISO-8601 UTC
    sha: str
    number: int | None = None      # None ⇒ direct push, not a PR
    section: str = "other"
    breaking: bool = False
    authors: list[str] = field(default_factory=list)
    summary: str = ""
    functions: list[str] = field(default_factory=list)
    live_url: str = ""
    upstream: bool = False


SECTIONS = (
    ("features", "Features"),
    ("refactors", "Refactors & performance"),
    ("security", "Security"),
    ("fixes", "Fixes"),
    ("other", "Other changes"),
    ("maintenance", "Maintenance"),
    ("upstream", "Upstream contributions"),
)
HIGHLIGHT_SECTIONS = ("features", "refactors")

_TYPE_SECTION = {
    "feat": "features", "feature": "features",
    "refactor": "refactors", "perf": "refactors",
    "fix": "fixes", "hotfix": "fixes", "revert": "fixes",
    "security": "security", "sec": "security",
    "docs": "maintenance", "doc": "maintenance", "chore": "maintenance",
    "test": "maintenance", "tests": "maintenance", "ci": "maintenance",
    "build": "maintenance", "style": "maintenance", "deps": "maintenance",
}
# Unknown types ("memory:", "hooks:", "gaius:") land in "other", NOT maintenance:
# a project-specific prefix is as likely to be real work as housekeeping, and
# collapsing it into a count would bury exactly the change someone needs to see.
_CONVENTIONAL_RE = re.compile(r"^(?P<type>[A-Za-z]+)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?:\s*\S")


def classify(title: str) -> tuple[str, bool]:
    """Section and breaking flag from a conventional-commit style title."""
    m = _CONVENTIONAL_RE.match(title.strip())
    breaking = "BREAKING" in title
    if not m:
        return "other", breaking
    return _TYPE_SECTION.get(m.group("type").lower(), "other"), breaking or bool(m.group("bang"))


# ── summaries ────────────────────────────────────────────────────────────────

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_SKIP_LINE_RE = re.compile(
    r"^(?:#|<!--|co-authored-by:|signed-off-by:|closes\s+#|fixes\s+#|refs?\s+#|🤖|---+$|\|)",
    re.IGNORECASE,
)
SUMMARY_MAX = 320


def redact(text: str) -> str:
    """Strip email addresses. Notes are posted to chat; a PR body may quote a
    customer's address or a private one, and a name is all the notes need."""
    return _EMAIL_RE.sub("[email]", text)


def summarize(body: str | None, limit: int = SUMMARY_MAX) -> str:
    """The PR's own opening paragraph, verbatim apart from markdown noise.

    Deliberately not model-written: a summary that paraphrases wrongly is worse
    than a short one, and agents here already write the PR body as the record.
    Skips headings, comments and trailer lines; a bullet list collapses to its
    first three bullets.
    """
    if not body:
        return ""
    block: list[str] = []
    bullets = False
    lead = ""
    for raw in body.replace("\r\n", "\n").split("\n"):
        line = raw.strip()
        if not line:
            # "…in two cases:" introduces the list below it; keep reading so the
            # summary is not a sentence that stops at its own colon.
            if block and not bullets and not lead and block[-1].endswith(":"):
                lead, block = " ".join(block), []
                continue
            if block:
                break
            continue
        if _SKIP_LINE_RE.match(line):
            if block:
                break
            continue
        is_bullet = bool(re.match(r"^(?:[-*+]|\d+[.)])\s+", line))
        if not block:
            bullets = is_bullet
        elif bullets and not is_bullet:
            # A continuation line of the previous bullet.
            block[-1] += " " + line
            continue
        elif not bullets and is_bullet:
            break
        block.append(re.sub(r"^(?:[-*+]|\d+[.)])\s+", "", line) if bullets else line)
        if bullets and len(block) >= 3:
            break
    text = "; ".join(block) if bullets else " ".join(block)
    if lead:
        text = f"{lead} {text}".strip() if bullets else lead
    text = re.sub(r"\*\*|__", "", text)
    text = redact(re.sub(r"\s+", " ", text)).strip()
    if len(text) > limit:
        cut = text[:limit].rsplit(" ", 1)[0].rstrip(",;:")
        text = cut + "…"
    return text


def find_live_url(body: str | None, live_hosts: list[str]) -> str:
    """First URL in the PR body whose host matches a configured live host."""
    if not body or not live_hosts:
        return ""
    host_re = re.compile(r"^(?:" + "|".join(live_hosts) + r")$", re.IGNORECASE)
    for m in re.finditer(r"https?://[^\s)<>\]\"'`]+", body):
        url = m.group(0).rstrip(".,;:")
        host = urllib.parse.urlparse(url).hostname or ""
        if host_re.match(host):
            return url
    return ""


# ── new functions ────────────────────────────────────────────────────────────

_JS_EXT = {".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte"}
# JS `function name(` also runs over Go/HTML/QML: UIs here embed their script
# in Go string literals, and those functions are real, user-facing additions.
_JS_FUNC_EXT = _JS_EXT | {".go", ".html", ".htm", ".qml"}
_DEF_PATTERNS: list[tuple[re.Pattern, set[str]]] = [
    (re.compile(r"^func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)\s*[\[(]"), {".go"}),
    (re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_]\w*)\s*\("), {".py", ""}),
    (re.compile(r"^\s*class\s+([A-Za-z_]\w*)\s*[(:]"), {".py", ""}),
    (re.compile(r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)\s*\("),
     _JS_FUNC_EXT),
    (re.compile(r"^\s*(?:export\s+)?(?:const|let)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?"
                r"(?:\([^)]*\)|[A-Za-z_$][\w$]*)\s*=>"), _JS_EXT),
    (re.compile(r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_]\w*)"), {".rs"}),
    (re.compile(r"^\s*(?:function\s+)?([A-Za-z_][\w-]*)\s*\(\)\s*\{"), {".sh", ".bash", ""}),
    (re.compile(r"^\s*(?:(?:public|private|internal|fileprivate|static|override|@\w+)\s+)*"
                r"func\s+([A-Za-z_]\w*)"), {".swift"}),
]
_TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec|testdata|vendor|node_modules)/"
    r"|_test\.go$|(?:^|/)test_[^/]*\.py$|_test\.py$|\.(?:test|spec)\.[jt]sx?$|\.min\.js$"
)
_SH_KEYWORDS = {"if", "for", "while", "until", "case", "function", "select"}


def new_functions(diff: str) -> list[str]:
    """Function/class names a unified diff ADDS, test and vendored files excluded.

    A name also present on a removed line anywhere in the diff is not new: that
    is a signature change or a move between files, not an addition.
    """
    added: list[str] = []
    removed: set[str] = set()
    ext = None
    path = ""
    for line in diff.splitlines():
        if line.startswith("diff --git "):
            ext, path = None, ""
            continue
        if line.startswith("+++ "):
            target = line[4:].strip()
            if target == "/dev/null":
                ext = None
                continue
            path = target[2:] if target.startswith("b/") else target
            ext = "" if "." not in Path(path).name else Path(path).suffix.lower()
            if _TEST_PATH_RE.search(path):
                ext = None
            continue
        if line.startswith("--- ") or ext is None:
            continue
        if line.startswith("+"):
            sign, text = "+", line[1:]
        elif line.startswith("-"):
            sign, text = "-", line[1:]
        else:
            continue
        for pattern, exts in _DEF_PATTERNS:
            if ext not in exts:
                continue
            m = pattern.match(text)
            if not m:
                continue
            name = m.group(1)
            if name in _SH_KEYWORDS:
                continue
            if sign == "+":
                if name not in added:
                    added.append(name)
            else:
                removed.add(name)
            break
    return [n for n in added if n not in removed]


# ── attribution ──────────────────────────────────────────────────────────────

_TRAILER_RE = re.compile(r"^co-authored-by:\s*(?P<name>[^<]*?)\s*<(?P<email>[^>]+)>", re.IGNORECASE | re.MULTILINE)


class Identities:
    """Maps git identities to display labels.

    Keys are lowercase: a bare email, ``name:<author name>`` or ``login:<forge
    login>``. An unmapped identity renders as its author name. An email is never
    rendered, mapped or not.
    """

    def __init__(self, cfg: dict):
        self.map = {k.lower(): v for k, v in (cfg.get("identities") or {}).items()}
        self.agents = list(cfg.get("agents") or [])
        self.identity_only = set(cfg.get("identity_only") or [])

    def label(self, name: str = "", email: str = "", login: str = "") -> str | None:
        for key in (email.lower(), f"name:{name.lower()}", f"login:{login.lower()}"):
            if key and key in self.map:
                return self.map[key]
        return None

    def known(self, commit: dict) -> bool:
        return bool(self.labels([commit], fallback=False))

    def labels(self, commits: list[dict], opener: str = "", fallback: bool = True) -> list[str]:
        """Who wrote this: authors plus trailers across all commits, most frequent first.

        A label in ``identity_only`` (the human whose alias commits must carry
        by convention) is dropped when an agent label is present: there it
        names the git identity, not the author.
        """
        counts: dict[str, int] = {}
        for c in commits:
            idents = [(c.get("author_name", ""), c.get("author_email", ""), c.get("login", ""))]
            idents += [(m.group("name"), m.group("email"), "") for m in _TRAILER_RE.finditer(c.get("message", ""))]
            for name, email, login in idents:
                lab = self.label(name, email, login)
                if lab is None and fallback and name:
                    lab = redact(name.strip())
                if lab:
                    counts[lab] = counts.get(lab, 0) + 1
        if opener:
            lab = self.label(login=opener)
            if lab:
                counts[lab] = counts.get(lab, 0) + 1
        out = sorted(counts, key=lambda k: (-counts[k], k))
        if any(a in out for a in self.agents):
            out = [a for a in out if a not in self.identity_only]
        return out


# ── HTTP ─────────────────────────────────────────────────────────────────────

class FetchError(RuntimeError):
    def __init__(self, msg: str, status: int | None = None):
        super().__init__(msg)
        self.status = status


CONNECT_TIMEOUT = 3
_GOOD_ADDR: dict[tuple, tuple] = {}


def _fast_connect(address, timeout=None, source_address=None):
    """Try every resolved address with a SHORT connect timeout; reuse the winner.

    A round-robin host can publish addresses that are dead from here (measured
    2026-09-29: 3 of our Forgejo host's 8 A records black-holed, 1 refused). The
    stdlib gives each address the whole request timeout in DNS order, so a
    call that drew a dead one first cost 30-90 s. curl's happy-eyeballs hides
    this, which is why a one-off curl never reproduces it.
    """
    infos = socket.getaddrinfo(address[0], address[1], 0, socket.SOCK_STREAM)
    good = _GOOD_ADDR.get(address)
    if good in infos:
        infos = [good] + [i for i in infos if i != good]
    last: OSError | None = None
    for n, info in enumerate(infos):
        af, kind, proto, _, sockaddr = info
        sock = socket.socket(af, kind, proto)
        # The last candidate gets the caller's full timeout: a single-address
        # host on a slow link (GitHub connects in 2+ s from here) must not be
        # cut off by the budget meant for skipping dead round-robin members.
        sock.settimeout(CONNECT_TIMEOUT if n < len(infos) - 1 else timeout)
        try:
            if source_address:
                sock.bind(source_address)
            sock.connect(sockaddr)
        except OSError as e:
            sock.close()
            last = e
            continue
        sock.settimeout(timeout)
        _GOOD_ADDR[address] = info
        return sock
    raise last or OSError(f"no usable address for {address[0]}")


class _FastHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = _fast_connect


class _FastHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_FastHTTPSConnection, req, context=self._context)


_OPENER = urllib.request.build_opener(_FastHTTPSHandler())


def _http(url: str, headers: dict, accept: str = "application/json", attempts: int = 3,
          max_bytes: int = 8 << 20) -> tuple[bytes, dict]:
    """GET with retry on transport failure only. An HTTP error status is an
    answer, not a flake, and is raised at once."""
    req = urllib.request.Request(url, headers={**headers, "Accept": accept, "User-Agent": "gaius-releases"})
    last: Exception | None = None
    for i in range(attempts):
        try:
            with _OPENER.open(req, timeout=30) as resp:
                return resp.read(max_bytes), dict(resp.headers)
        except urllib.error.HTTPError as e:
            raise FetchError(f"HTTP {e.code} {url.split('?')[0]}", status=e.code) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            last = e
            time.sleep(1 + i)
    raise FetchError(f"unreachable {url.split('?')[0]}: {last}")


def _parse_ts(s: str | None) -> dt.datetime | None:
    if not s:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(dt.timezone.utc)


def _iso(t: dt.datetime) -> str:
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ── forges ───────────────────────────────────────────────────────────────────
# Every forge normalizes to the same dict shapes so collect() never branches on
# forge type:
#   repo   {full_name, default_branch}
#   pr     {number, title, body, url, merged_at: datetime, merge_sha, opener}
#   commit {sha, message, author_name, author_email, login, url, date: datetime, parents: int,
#           parent_shas: [first parent, ...]}   (branch listings are tip-first)

class Forgejo:
    kind = "forgejo"

    def __init__(self, cfg: dict):
        self.url = cfg["url"].rstrip("/")
        self.name = urllib.parse.urlparse(self.url).hostname or self.url
        token = os.environ.get(cfg.get("token_env", "FORGEJO_TOKEN"), "")
        self.headers = {"Authorization": f"token {token}"} if token else {}
        self.owners = set(cfg.get("owners") or [])
        self._search: tuple | None = None

    def _get(self, path: str, **params):
        q = urllib.parse.urlencode(params)
        body, _ = _http(f"{self.url}/api/v1{path}{'?' + q if q else ''}", self.headers)
        return json.loads(body)

    def repos(self, since: dt.datetime) -> list[dict]:
        out = []
        for page in range(1, 41):
            data = self._get("/repos/search", limit=50, page=page, sort="updated", order="desc").get("data") or []
            for r in data:
                if (_parse_ts(r.get("updated_at")) or since) < since:
                    return out
                # A pull mirror's history belongs to the forge it mirrors; count it there.
                if r.get("mirror") or r.get("archived") or r.get("empty"):
                    continue
                if self.owners and r["full_name"].split("/")[0] not in self.owners:
                    continue
                out.append({"full_name": r["full_name"], "default_branch": r.get("default_branch") or "main"})
            if len(data) < 50:
                return out
        return out

    def _merged_since(self, start: dt.datetime) -> dict[str, list[dict]]:
        """Every PR merged since start, across all repos, from ONE search.

        Not /repos/{o}/{r}/pulls: that list computes per-PR merge state and took
        47 s for one page of a busy repo (measured 2026-09-29), where the
        cross-repo issue search answers in ~2 s. No `before`: it bounds UPDATED
        time, so a comment after the merge would drop the PR from its window.
        """
        if self._search is None or self._search[0] != start:
            by_repo: dict[str, list[dict]] = {}
            for page in range(1, 41):
                data = self._get("/repos/issues/search", type="pulls", state="closed",
                                 since=_iso(start), limit=50, page=page)
                for it in data:
                    merged = _parse_ts((it.get("pull_request") or {}).get("merged_at"))
                    if not merged:
                        continue
                    repo = (it.get("repository") or {}).get("full_name") or ""
                    by_repo.setdefault(repo, []).append({
                        "number": it["number"], "title": it.get("title") or "", "body": it.get("body") or "",
                        "url": it.get("html_url") or "", "merged_at": merged,
                        # Merge commits have 2 parents and are skipped as direct pushes
                        # anyway; the PR's own commits are what the SHA claim needs.
                        "merge_sha": "", "opener": (it.get("user") or {}).get("login") or ""})
                if len(data) < 50:
                    break
            self._search = (start, by_repo)
        return self._search[1]

    def merged_prs(self, repo: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
        return [p for p in self._merged_since(start).get(repo["full_name"], []) if start <= p["merged_at"] < end]

    def _commit(self, c: dict) -> dict:
        meta = c.get("commit") or {}
        author = meta.get("author") or {}
        return {"sha": c.get("sha") or "", "message": meta.get("message") or "",
                "author_name": author.get("name") or "", "author_email": author.get("email") or "",
                "login": (c.get("author") or {}).get("login") or "", "url": c.get("html_url") or "",
                "date": _parse_ts(c.get("created") or (meta.get("committer") or {}).get("date")),
                "parents": len(c.get("parents") or []),
                "parent_shas": [x.get("sha") or "" for x in c.get("parents") or []]}

    def pr_commits(self, repo: dict, number: int) -> list[dict]:
        data = self._get(f"/repos/{repo['full_name']}/pulls/{number}/commits", limit=100,
                         stat="false", verification="false", files="false")
        return [self._commit(c) for c in data]

    def pr_diff(self, repo: dict, number: int) -> str:
        body, _ = _http(f"{self.url}/api/v1/repos/{repo['full_name']}/pulls/{number}.diff",
                        self.headers, accept="text/plain")
        return body.decode("utf-8", "replace")

    def branch_commits(self, repo: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
        # Forgejo accepts since/until here and IGNORES them (measured 2026-09-29:
        # a one-day window returned commits back to 09-09, ~2 s a page). Page
        # newest-first ourselves and stop at the first page wholly before start.
        out = []
        for page in range(1, 21):
            data = self._get(f"/repos/{repo['full_name']}/commits", sha=repo["default_branch"],
                             limit=50, page=page, stat="false", verification="false", files="false")
            commits = [self._commit(c) for c in data]
            out += commits
            if len(data) < 50 or all(c["date"] and c["date"] < start for c in commits):
                break
        return out

    def file_exists(self, repo: str, path: str, ref: str) -> bool:
        try:
            self._get(f"/repos/{repo}/contents/{urllib.parse.quote(path)}", ref=ref)
            return True
        except FetchError:
            return False


class GitHub:
    kind = "github"

    def __init__(self, cfg: dict):
        self.api = (cfg.get("url") or "https://api.github.com").rstrip("/")
        self.name = "github.com"
        token = os.environ.get(cfg.get("token_env", "GITHUB_TOKEN"), "")
        self.headers = {"Authorization": f"Bearer {token}", "X-GitHub-Api-Version": "2022-11-28"} if token else {}
        self.owners = list(cfg.get("owners") or [])
        self.upstream_authors = list(cfg.get("upstream_authors") or [])

    def _get(self, url: str, accept: str = "application/vnd.github+json"):
        body, headers = _http(url if url.startswith("http") else self.api + url, self.headers, accept=accept)
        nxt = ""
        for part in (headers.get("Link") or headers.get("link") or "").split(","):
            if 'rel="next"' in part:
                nxt = part.split(";")[0].strip().strip("<>")
        return json.loads(body), nxt

    def repos(self, since: dt.datetime) -> list[dict]:
        out = []
        for owner in self.owners:
            url = f"/orgs/{owner}/repos?sort=pushed&direction=desc&per_page=100"
            try:
                data, nxt = self._get(url)
            except FetchError as e:
                if e.status != 404:  # only "not an org" means "try it as a user"
                    raise
                data, nxt = self._get(f"/users/{owner}/repos?type=owner&sort=pushed&direction=desc&per_page=100")
            while True:
                stop = False
                for r in data:
                    if (_parse_ts(r.get("pushed_at")) or since) < since:
                        stop = True
                        break
                    if r.get("archived"):
                        continue
                    out.append({"full_name": r["full_name"], "default_branch": r.get("default_branch") or "main"})
                if stop or not nxt:
                    break
                data, nxt = self._get(nxt)
        return out

    def merged_prs(self, repo: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
        out = []
        url = (f"/repos/{repo['full_name']}/pulls?state=closed&base={urllib.parse.quote(repo['default_branch'])}"
               f"&sort=updated&direction=desc&per_page=50")
        for _ in range(20):
            data, nxt = self._get(url)
            for p in data:
                if (_parse_ts(p.get("updated_at")) or start) < start:
                    return out
                merged = _parse_ts(p.get("merged_at"))
                if not merged or not (start <= merged < end):
                    continue
                out.append({"number": p["number"], "title": p.get("title") or "", "body": p.get("body") or "",
                            "url": p.get("html_url") or "", "merged_at": merged,
                            "merge_sha": p.get("merge_commit_sha") or "",
                            "opener": (p.get("user") or {}).get("login") or ""})
            if not nxt:
                return out
            url = nxt
        return out

    def _commit(self, c: dict) -> dict:
        meta = c.get("commit") or {}
        author = meta.get("author") or {}
        return {"sha": c.get("sha") or "", "message": meta.get("message") or "",
                "author_name": author.get("name") or "", "author_email": author.get("email") or "",
                "login": (c.get("author") or {}).get("login") or "", "url": c.get("html_url") or "",
                "date": _parse_ts((meta.get("committer") or {}).get("date")),
                "parents": len(c.get("parents") or []),
                "parent_shas": [x.get("sha") or "" for x in c.get("parents") or []]}

    def pr_commits(self, repo: dict, number: int) -> list[dict]:
        data, _ = self._get(f"/repos/{repo['full_name']}/pulls/{number}/commits?per_page=100")
        return [self._commit(c) for c in data]

    def pr_diff(self, repo: dict, number: int) -> str:
        body, _ = _http(f"{self.api}/repos/{repo['full_name']}/pulls/{number}", self.headers,
                        accept="application/vnd.github.v3.diff")
        return body.decode("utf-8", "replace")

    def branch_commits(self, repo: dict, start: dt.datetime, end: dt.datetime) -> list[dict]:
        out = []
        url = (f"/repos/{repo['full_name']}/commits?sha={urllib.parse.quote(repo['default_branch'])}"
               f"&since={_iso(start)}&until={_iso(end)}&per_page=100")
        for _ in range(10):
            data, nxt = self._get(url)
            out += [self._commit(c) for c in data]
            if not nxt:
                break
            url = nxt
        return out

    def upstream_prs(self, start: dt.datetime, end: dt.datetime) -> list[dict]:
        """PRs our people merged into repos we do not own (they ship there, not here)."""
        out = []
        for login in self.upstream_authors:
            q = f"is:pr is:merged author:{login} merged:{_iso(start)}..{_iso(end)}"
            q += "".join(f" -user:{o}" for o in self.owners)
            data, _ = self._get(f"/search/issues?q={urllib.parse.quote(q)}&per_page=50")
            for it in data.get("items") or []:
                merged = _parse_ts((it.get("pull_request") or {}).get("merged_at"))
                if not merged or not (start <= merged < end):
                    continue
                repo = "/".join((it.get("repository_url") or "").split("/")[-2:])
                out.append({"number": it["number"], "title": it.get("title") or "", "body": it.get("body") or "",
                            "url": it.get("html_url") or "", "merged_at": merged, "repo": repo,
                            "opener": (it.get("user") or {}).get("login") or ""})
        return out


FORGE_TYPES = {"forgejo": Forgejo, "github": GitHub}


# ── collection ───────────────────────────────────────────────────────────────

def _subject(message: str) -> str:
    return (message or "").split("\n", 1)[0].strip()


def _first_parent_chain(commits: list[dict]) -> set[str]:
    """SHAs on the first-parent walk from the branch tip (commits[0])."""
    by_sha = {c["sha"]: c for c in commits}
    chain: set[str] = set()
    cur = commits[0]["sha"] if commits else None
    while cur in by_sha and cur not in chain:
        chain.add(cur)
        parents = by_sha[cur].get("parent_shas") or []
        cur = parents[0] if parents else None
    return chain


FETCH_WORKERS = 8


def _try(fn, *args):
    try:
        return fn(*args)
    except FetchError as e:
        return e


def _pmap(fn, items: list) -> list:
    """fn over items on a thread pool, results in input order; a FetchError is
    returned in its slot, never raised, so one dead repo cannot sink the rest."""
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(FETCH_WORKERS, len(items))) as pool:
        return list(pool.map(lambda it: _try(fn, it), items))


def collect(forges: list, cfg: dict, start: dt.datetime, end: dt.datetime,
            errors: list[str] | None = None) -> list[Change]:
    """Every change merged to a default branch in [start, end), deduplicated.

    Forges are read in config order and the first one to report a SHA owns it,
    so list the primary forge first: a push mirror shows the same commits
    again, and without the global SHA set every mirrored merge would reappear
    as a "direct push" on the mirror.
    """
    errors = errors if errors is not None else []
    ids = Identities(cfg)
    skip = set(cfg.get("skip_repos") or [])
    live_hosts = list(cfg.get("live_hosts") or [])
    changes: list[Change] = []
    claimed: set[str] = set()
    claimed_subjects: set[tuple[str, str]] = set()
    repos_by_forge = []

    # Fetches run concurrently (a forge call is seconds over a slow link, and a
    # week is hundreds of them); every claim/dedupe step below stays sequential
    # in config order, so the result does not depend on which fetch lands first.
    for forge in forges:
        try:
            repos = [r for r in forge.repos(start) if r["full_name"] not in skip]
        except FetchError as e:
            errors.append(f"{forge.name}: repo list: {e}")
            continue
        repos_by_forge.append((forge, repos))
        listed = _pmap(lambda r: forge.merged_prs(r, start, end), repos)
        work = []
        for repo, prs in zip(repos, listed):
            if isinstance(prs, Exception):
                errors.append(f"{forge.name}/{repo['full_name']}: pulls: {prs}")
                continue
            work += [(repo, pr) for pr in prs]
        fetched = _pmap(lambda rp: (_try(forge.pr_commits, rp[0], rp[1]["number"]),
                                    _try(forge.pr_diff, rp[0], rp[1]["number"])), work)
        for (repo, pr), (commits, diff) in zip(work, fetched):
            if pr["merge_sha"] and pr["merge_sha"] in claimed:
                continue  # the same merge, seen on another forge
            where = f"{forge.name}/{repo['full_name']}#{pr['number']}"
            if isinstance(commits, Exception):
                errors.append(f"{where}: commits: {commits}")
                commits = []
            if isinstance(diff, Exception):
                errors.append(f"{where}: diff: {diff}")
                diff = ""
            claimed.add(pr["merge_sha"])
            base = repo["full_name"].split("/")[-1]
            for c in commits:
                claimed.add(c["sha"])
                claimed_subjects.add((base, _subject(c["message"])))
            section, breaking = classify(pr["title"])
            changes.append(Change(
                forge=forge.name, repo=repo["full_name"], title=redact(pr["title"]), url=pr["url"],
                merged_at=_iso(pr["merged_at"]), sha=pr["merge_sha"], number=pr["number"],
                section=section, breaking=breaking, authors=ids.labels(commits, pr["opener"]),
                summary=summarize(pr["body"]), functions=new_functions(diff),
                live_url=find_live_url(pr["body"], live_hosts)))

    # Direct pushes, only once every forge's PRs have claimed their commits.
    for forge, repos in repos_by_forge:
        listed = _pmap(lambda r: forge.branch_commits(r, start, end), repos)
        for repo, commits in zip(repos, listed):
            if isinstance(commits, Exception):
                errors.append(f"{forge.name}/{repo['full_name']}: commits: {commits}")
                continue
            base = repo["full_name"].split("/")[-1]
            pushed = _first_parent_chain(commits)
            for c in commits:
                # Only the first-parent chain was pushed to the branch. A PR's own
                # commits sit on the second parent of its merge and carry their
                # AUTHORING date: a PR merged tomorrow would otherwise show today
                # as a pile of direct pushes (measured 2026-09-29, agent-memory #126).
                if c["sha"] not in pushed or c["sha"] in claimed or c["parents"] > 1:
                    continue
                # A rebase-merge rewrites SHAs; the subject survives it.
                if (base, _subject(c["message"])) in claimed_subjects:
                    continue
                # Upstream syncs into a fork carry hundreds of commits nobody here
                # wrote. A direct push is ours only if its identity is ours.
                if not ids.known(c):
                    continue
                if not c["date"] or not (start <= c["date"] < end):
                    continue
                claimed.add(c["sha"])
                title = _subject(c["message"])
                section, breaking = classify(title)
                changes.append(Change(
                    forge=forge.name, repo=repo["full_name"], title=redact(title), url=c["url"],
                    merged_at=_iso(c["date"]), sha=c["sha"], section=section, breaking=breaking,
                    authors=ids.labels([c]), summary=summarize(c["message"].split("\n", 1)[1]
                                                               if "\n" in c["message"] else "")))

    for forge in forges:
        if not getattr(forge, "upstream_authors", None):
            continue
        try:
            ups = forge.upstream_prs(start, end)
        except FetchError as e:
            errors.append(f"{forge.name}: upstream search: {e}")
            continue
        for pr in ups:
            changes.append(Change(
                forge=forge.name, repo=pr["repo"], title=redact(pr["title"]), url=pr["url"],
                merged_at=_iso(pr["merged_at"]), sha="", number=pr["number"], section="upstream",
                authors=ids.labels([], pr["opener"]), summary=summarize(pr["body"]), upstream=True))

    changes.sort(key=lambda c: (c.repo.lower(), c.merged_at))
    return changes


# ── windows ──────────────────────────────────────────────────────────────────

def _tz(cfg: dict):
    name = cfg.get("timezone")
    if name and ZoneInfo is not None:
        return ZoneInfo(name)
    return dt.datetime.now().astimezone().tzinfo


def day_window(day: dt.date, tz) -> tuple[dt.datetime, dt.datetime]:
    start = dt.datetime.combine(day, dt.time(0), tzinfo=tz)
    end = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(0), tzinfo=tz)
    return start.astimezone(dt.timezone.utc), end.astimezone(dt.timezone.utc)


def week_window(year: int, week: int, tz) -> tuple[dt.datetime, dt.datetime]:
    monday = dt.date.fromisocalendar(year, week, 1)
    start, _ = day_window(monday, tz)
    end, _ = day_window(monday + dt.timedelta(days=7), tz)
    return start, end


def parse_week(s: str) -> tuple[int, int]:
    m = re.fullmatch(r"(\d{4})-?W(\d{1,2})", s.strip(), re.IGNORECASE)
    if not m:
        raise ValueError(f"week must look like 2026-W39, got {s!r}")
    return int(m.group(1)), int(m.group(2))


# ── rendering ────────────────────────────────────────────────────────────────

FUNCTIONS_SHOWN = 10


def _ref(c: Change) -> str:
    short = c.repo.split("/")[-1]
    return f"{short} #{c.number}" if c.number is not None else f"{short} {c.sha[:7]}"


def _agent_tally(changes: list[Change]) -> list[tuple[str, int]]:
    counts: dict[str, int] = {}
    for c in changes:
        for a in c.authors:
            counts[a] = counts.get(a, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))


def _by_section(changes: list[Change]) -> dict[str, list[Change]]:
    out: dict[str, list[Change]] = {k: [] for k, _ in SECTIONS}
    for c in changes:
        out[c.section].append(c)
    return out


def _functions_text(fns: list[str]) -> str:
    shown = ", ".join(f"`{f}`" for f in fns[:FUNCTIONS_SHOWN])
    more = len(fns) - FUNCTIONS_SHOWN
    return shown + (f" (+{more} more)" if more > 0 else "")


def _entry_md(c: Change, full: bool) -> list[str]:
    head = f"- **{c.title}**{' ⚠️ breaking' if c.breaking else ''} ([{_ref(c)}]({c.url}))"
    if c.authors:
        head += " · " + ", ".join(c.authors)
    if c.number is None:
        head += " · direct push"
    lines = [head]
    if full:
        if c.summary:
            lines.append(f"  {c.summary}")
        if c.functions:
            lines.append(f"  New functions: {_functions_text(c.functions)}")
    if c.live_url:
        lines.append(f"  Live: {c.live_url}")
    return lines


def render_markdown(changes: list[Change], title: str, window: str, generated: str,
                    errors: list[str], live: dict, weekly: bool = False) -> str:
    own = [c for c in changes if not c.upstream]
    repos = sorted({c.repo for c in own})
    tally = " · ".join(f"{a} {n}" for a, n in _agent_tally(own))
    out = [f"# {title}", ""]
    out.append(f"{len(own)} change{'s' if len(own) != 1 else ''} merged across {len(repos)} "
               f"repo{'s' if len(repos) != 1 else ''}" + (f" · {tally}" if tally else ""))
    out.append(f"Window: {window} · generated {generated}")
    if errors:
        out += ["", f"> ⚠️ **Partial.** {len(errors)} read(s) failed. A failed repo or PR list can hide whole "
                "entries; a failed commit or diff read leaves an entry without its authors or functions. "
                "Either way this is not the same as nothing shipping:"]
        out += [f"> - {e}" for e in errors]
    if not changes:
        out += ["", "Nothing merged to a default branch in this window."]
        return "\n".join(out) + "\n"

    secs = _by_section(changes)
    for key, heading in SECTIONS:
        items = secs[key]
        if not items:
            continue
        out += ["", f"## {heading}" + (f" ({len(items)})" if key in ("fixes", "maintenance") else "")]
        if key == "maintenance" and weekly:
            per: dict[str, int] = {}
            for c in items:
                per[c.repo] = per.get(c.repo, 0) + 1
            out += [f"- {r}: {n}" for r, n in sorted(per.items())]
            continue
        full = key in HIGHLIGHT_SECTIONS or key in ("security", "other", "upstream") or not weekly
        last_repo = None
        for c in items:
            if c.repo != last_repo:
                link = live.get(c.repo)
                out += ["", f"### {c.repo}" + (f" · {link}" if link else "")]
                last_repo = c.repo
            out += _entry_md(c, full=full and key != "maintenance")
    return "\n".join(out) + "\n"


CHAT_LIMIT = 3800


def render_chat(changes: list[Change], title: str, errors: list[str], notes_link: str,
                notes_path: str) -> str:
    """Google Chat text: bold with *, links as <url|text>. Highlights first;
    lower sections degrade to counts before the message would overflow."""
    own = [c for c in changes if not c.upstream]
    tally = " · ".join(f"{a} {n}" for a, n in _agent_tally(own))
    header = [f"*{title}*", f"{len(own)} merged" + (f" · {tally}" if tally else "")]
    if errors:
        header.append(f"⚠️ partial: {len(errors)} source(s) unreadable, see the notes")
    footer = [f"Full notes: <{notes_link}|{notes_path}>" if notes_link else f"Full notes: {notes_path} in agent-memory"]
    if not changes:
        return "\n".join(header + ["Nothing merged to a default branch."] + footer)

    def line(c: Change) -> str:
        who = f" · {', '.join(c.authors)}" if c.authors else ""
        live = f" · <{c.live_url}|live>" if c.live_url else ""
        return f"• <{c.url}|{_ref(c)}> {c.title}{who}{live}"

    secs = _by_section(changes)
    blocks: list[tuple[str, list[str]]] = []
    for key, heading in SECTIONS:
        if secs[key]:
            blocks.append((f"*{heading}* ({len(secs[key])})", [line(c) for c in secs[key]]))
    body: list[str] = []
    used = sum(len(s) + 1 for s in header + footer)
    for heading, lines in blocks:
        if used + len(heading) + 1 > CHAT_LIMIT:
            break
        body.append(heading)
        used += len(heading) + 1
        for i, ln in enumerate(lines):
            if used + len(ln) + 1 > CHAT_LIMIT - 40:
                rest = f"  …and {len(lines) - i} more in the notes"
                body.append(rest)
                used += len(rest) + 1
                break
            body.append(ln)
            used += len(ln) + 1
    return "\n".join(header + body + footer)


def post_chat(webhook: str, text: str) -> None:
    data = json.dumps({"text": text}).encode()
    req = urllib.request.Request(webhook, data=data, method="POST",
                                 headers={"Content-Type": "application/json; charset=UTF-8"})
    for i in range(3):
        try:
            with _OPENER.open(req, timeout=30) as resp:
                if resp.status == 200:
                    return
                raise FetchError(f"chat webhook HTTP {resp.status}")
        except urllib.error.HTTPError as e:
            raise FetchError(f"chat webhook HTTP {e.code}") from None
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            time.sleep(1 + i)
    raise FetchError("chat webhook unreachable")


# ── command ──────────────────────────────────────────────────────────────────

def load_config(path: Path) -> dict:
    if not path.is_file():
        raise SystemExit(f"gaius releases: no config at {path} (see `gaius releases --help`)")
    return json.loads(path.read_text())


def _default_out() -> Path:
    try:
        from gaius._core import MEMORY_DIR
    except Exception:  # pragma: no cover
        MEMORY_DIR = None
    return Path(MEMORY_DIR) / "releases" if MEMORY_DIR else Path.cwd() / "releases"


def build(forges, cfg: dict, start, end, title: str, window: str, weekly: bool = False):
    errors: list[str] = []
    changes = collect(forges, cfg, start, end, errors)
    generated = dt.datetime.now(_tz(cfg)).strftime("%Y-%m-%d %H:%M %Z")
    md = render_markdown(changes, title, window, generated, errors, cfg.get("live") or {}, weekly=weekly)
    data = {"title": title, "window": {"start": _iso(start), "end": _iso(end)}, "generated": generated,
            "partial": bool(errors), "errors": errors, "changes": [asdict(c) for c in changes]}
    return changes, errors, md, data


def _notes_link(forges, cfg: dict, rel: str) -> str:
    notes = cfg.get("notes") or {}
    tmpl = notes.get("link_template")
    if not tmpl:
        return ""
    for f in forges:
        if isinstance(f, Forgejo) and f.url == (notes.get("forge") or "").rstrip("/"):
            if f.file_exists(notes["repo"], f"releases/{rel}", notes.get("ref", "main")):
                return tmpl.format(path=rel)
    return ""


def _write(out: Path, rel: str, md: str, data: dict) -> Path:
    path = out / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(md)
    path.with_suffix(".json").write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    return path


def cmd_releases(argv) -> int:
    p = argparse.ArgumentParser(prog="gaius releases", description=__doc__.split("\n\n")[0],
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("period", choices=("daily", "weekly"))
    p.add_argument("--date", help="daily: local calendar day YYYY-MM-DD (default: yesterday)")
    p.add_argument("--week", help="weekly: ISO week YYYY-Www (default: last complete week)")
    p.add_argument("--backfill", type=int, default=0,
                   help="daily: also write the N days before --date that have no notes yet (never posted)")
    p.add_argument("--post", action="store_true", help="post the headlines to the chat webhook")
    p.add_argument("--stdout", action="store_true", help="print the markdown, write nothing")
    p.add_argument("--config", type=Path, help="default: <out>/sources.json")
    p.add_argument("--out", type=Path, help="default: <memory dir>/releases")
    a = p.parse_args(argv)

    out = a.out or _default_out()
    cfg = load_config(a.config or out / "sources.json")
    tz = _tz(cfg)
    forges = [FORGE_TYPES[f["type"]](f) for f in cfg.get("forges") or []]
    today = dt.datetime.now(tz).date()
    targets: list[tuple[str, str, str, tuple, bool]] = []  # (rel, title, window, (start,end), post)

    if a.period == "daily":
        day = dt.date.fromisoformat(a.date) if a.date else today - dt.timedelta(days=1)
        for back in range(a.backfill, 0, -1):
            d = day - dt.timedelta(days=back)
            if not (out / "daily" / f"{d}.md").exists():
                targets.append((f"daily/{d}.md", f"Release notes · {d:%a %Y-%m-%d}",
                                f"{d} 00:00–24:00 {tz}", day_window(d, tz), False))
        targets.append((f"daily/{day}.md", f"Release notes · {day:%a %Y-%m-%d}",
                        f"{day} 00:00–24:00 {tz}", day_window(day, tz), a.post))
    else:
        if a.week:
            year, week = parse_week(a.week)
        else:
            year, week, _ = (today - dt.timedelta(days=7)).isocalendar()
        start, end = week_window(year, week, tz)
        monday = dt.date.fromisocalendar(year, week, 1)
        targets.append((f"weekly/{year}-W{week:02d}.md", f"Release notes · week {year}-W{week:02d}",
                        f"{monday} to {monday + dt.timedelta(days=6)} {tz}", (start, end), a.post))

    rc = 0
    for rel, title, window, (start, end), post in targets:
        changes, errors, md, data = build(forges, cfg, start, end, title, window,
                                          weekly=rel.startswith("weekly/"))
        if a.stdout:
            sys.stdout.write(md)
        else:
            path = _write(out, rel, md, data)
            print(f"wrote {path} ({len(changes)} changes{', PARTIAL' if errors else ''})")
        if errors:
            rc = 1
            for e in errors:
                print(f"  unreadable: {e}", file=sys.stderr)
        if post:
            webhook = os.environ.get((cfg.get("chat") or {}).get("webhook_env", "GAIUS_RELEASES_WEBHOOK"), "")
            if not webhook:
                print("gaius releases: --post but the chat webhook env is empty; notes written, NOT posted",
                      file=sys.stderr)
                rc = 1
                continue
            text = render_chat(changes, title, errors, _notes_link(forges, cfg, rel), f"releases/{rel}")
            try:
                post_chat(webhook, text)
                print("posted")
            except FetchError as e:
                print(f"gaius releases: post failed: {e}", file=sys.stderr)
                rc = 1
    return rc
