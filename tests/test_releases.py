"""gaius releases: pin what makes the notes trustworthy.

Pure functions plus a fake forge; no network, no MEMORY_DIR.
"""
import datetime as dt
import json

import pytest

from gaius import releases as rel

UTC = dt.timezone.utc
START = dt.datetime(2026, 9, 27, 15, 0, tzinfo=UTC)   # 2026-09-28 00:00 Asia/Tokyo
END = dt.datetime(2026, 9, 28, 15, 0, tzinfo=UTC)
IN = dt.datetime(2026, 9, 28, 3, 0, tzinfo=UTC)
BEFORE = dt.datetime(2026, 9, 27, 14, 59, tzinfo=UTC)

CFG = {
    "identities": {
        "agent-a@example.com": "Claude", "agent-b@example.com": "Codex", "login:agent-a": "Claude",
        "name:jane": "Jane", "jane@users.example.com": "Jane",
    },
    "agents": ["Claude", "Codex"],
    "identity_only": ["Jane"],
    "live_hosts": [r"app\.example\.com"],
}


def commit(sha, msg, name="Jane", email="jane@users.example.com", date=IN, parents=1, login="", parent_shas=None):
    return {"sha": sha, "message": msg, "author_name": name, "author_email": email, "login": login,
            "url": f"https://forge/c/{sha}", "date": date, "parents": parents, "parent_shas": parent_shas}


def _linked(commits):
    """A branch listing is tip-first; unless a test says otherwise, each
    commit's first parent is the next one listed (a straight line)."""
    out = [dict(c) for c in commits]
    for i, c in enumerate(out):
        if c["parent_shas"] is None:
            c["parent_shas"] = [out[i + 1]["sha"]] if i + 1 < len(out) else []
    return out


class FakeForge:
    def __init__(self, name, repos, prs=None, pr_commits=None, diffs=None, branch=None, upstream=None):
        self.name = name
        self._repos = repos
        self._prs = prs or {}
        self._pr_commits = pr_commits or {}
        self._diffs = diffs or {}
        self._branch = branch or {}
        self.upstream_authors = ["jane"] if upstream is not None else []
        self._upstream = upstream or []

    def repos(self, since):
        return [{"full_name": r, "default_branch": "main"} for r in self._repos]

    def merged_prs(self, repo, start, end):
        return [p for p in self._prs.get(repo["full_name"], []) if start <= p["merged_at"] < end]

    def pr_commits(self, repo, n):
        return self._pr_commits.get((repo["full_name"], n), [])

    def pr_diff(self, repo, n):
        d = self._diffs.get((repo["full_name"], n), "")
        if isinstance(d, Exception):
            raise d
        return d

    def branch_commits(self, repo, start, end):
        return _linked(self._branch.get(repo["full_name"], []))

    def upstream_prs(self, start, end):
        return self._upstream


def pr(n, title, merge_sha, body="", merged_at=IN, opener=""):
    return {"number": n, "title": title, "body": body, "url": f"https://forge/pr/{n}",
            "merged_at": merged_at, "merge_sha": merge_sha, "opener": opener}


# ── collection ──────────────────────────────────────────────────────────────

def test_mirror_does_not_turn_a_merge_into_a_direct_push():
    # Primary forge has the PR; the push mirror shows the same commits on main.
    commits = [commit("c1", "feat: thing\n\nCo-Authored-By: A <agent-a@example.com>")]
    primary = FakeForge("forgejo", ["org/app"], prs={"org/app": [pr(7, "feat: thing", "m1")]},
                        pr_commits={("org/app", 7): commits},
                        branch={"org/app": commits + [commit("m1", "Merge pull request 'feat: thing' (#7)", parents=2)]})
    mirror = FakeForge("github", ["org/app"], branch={"org/app": commits})
    changes = rel.collect([primary, mirror], CFG, START, END)
    assert [(c.forge, c.number) for c in changes] == [("forgejo", 7)]


def test_direct_push_seen_on_a_mirror_counts_once():
    # No PR claims it, so only the global SHA set stops the mirror's copy.
    push = commit("d1", "fix: hotfix on main", name="A", email="agent-a@example.com")
    primary = FakeForge("forgejo", ["org/app"], branch={"org/app": [push]})
    mirror = FakeForge("github", ["org/app"], branch={"org/app": [push]})
    assert [c.forge for c in rel.collect([primary, mirror], CFG, START, END)] == ["forgejo"]


def test_pr_merged_after_the_window_is_not_todays_direct_push():
    # The PR's commit was AUTHORED in the window but reached main through a
    # merge after it: it is tomorrow's PR, not a push today.
    late = dt.datetime(2026, 9, 29, 1, 0, tzinfo=UTC)
    f = FakeForge("f", ["org/app"], branch={"org/app": [
        commit("m", "Merge pull request 'fix: x' (#126)", date=late, parents=2, parent_shas=["base", "side"]),
        commit("side", "fix: x", name="A", email="agent-a@example.com", parent_shas=["base"]),
        commit("base", "docs: pushed today", name="A", email="agent-a@example.com", parent_shas=[]),
    ]})
    assert [c.sha for c in rel.collect([f], CFG, START, END)] == ["base"]


def test_rebase_merge_is_claimed_by_subject():
    # A rebase-merge rewrites the SHA; the subject is the only thing that survives.
    f = FakeForge("f", ["org/app"], prs={"org/app": [pr(3, "fix: bug", "rebased-tip")]},
                  pr_commits={("org/app", 3): [commit("orig", "fix: bug")]},
                  branch={"org/app": [commit("rebased", "fix: bug")]})
    assert len(rel.collect([f], CFG, START, END)) == 1


def test_direct_push_needs_a_known_identity():
    # An upstream sync into a fork carries commits nobody here wrote.
    f = FakeForge("f", ["me/fork"], branch={"me/fork": [
        commit("u1", "upstream: their change", name="Stranger", email="s@else.example"),
        commit("d1", "docs: our note", name="A", email="agent-a@example.com"),
    ]})
    changes = rel.collect([f], CFG, START, END)
    assert [(c.sha, c.number, c.section) for c in changes] == [("d1", None, "maintenance")]


def test_window_is_half_open():
    f = FakeForge("f", ["org/app"], prs={"org/app": [
        pr(1, "feat: late yesterday", "a", merged_at=BEFORE),
        pr(2, "feat: first thing today", "b", merged_at=START),
        pr(3, "feat: tomorrow", "c", merged_at=END),
    ]})
    assert [c.number for c in rel.collect([f], CFG, START, END)] == [2]


def test_unreadable_diff_is_reported_not_silently_empty():
    f = FakeForge("f", ["org/app"], prs={"org/app": [pr(1, "feat: x", "a")]},
                  diffs={("org/app", 1): rel.FetchError("HTTP 500 /diff")})
    errors = []
    changes = rel.collect([f], CFG, START, END, errors)
    assert len(changes) == 1 and errors and "diff" in errors[0]


def test_upstream_prs_get_their_own_section():
    f = FakeForge("github", [], upstream=[{"number": 9, "title": "fix(flannel): recover vxlan", "body": "",
                                           "url": "https://gh/up/9", "merged_at": IN, "repo": "up/proj",
                                           "opener": "jane"}])
    (c,) = rel.collect([f], CFG, START, END)
    assert c.section == "upstream" and c.upstream and c.repo == "up/proj"


# ── attribution ─────────────────────────────────────────────────────────────

def test_agents_come_from_trailers_and_convention_author_drops():
    ids = rel.Identities(CFG)
    commits = [commit("1", "feat: x\n\nCo-Authored-By: B <agent-b@example.com>"),
               commit("2", "fix: y\n\nCo-Authored-By: B <agent-b@example.com>\nCo-Authored-By: A <agent-a@example.com>")]
    # Jane authors every commit only because agent commits must carry her alias.
    assert ids.labels(commits) == ["Codex", "Claude"]


def test_human_only_work_keeps_the_human():
    assert rel.Identities(CFG).labels([commit("1", "fix: by hand")]) == ["Jane"]


def test_unmapped_identity_renders_a_name_never_an_email():
    labels = rel.Identities(CFG).labels([commit("1", "x", name="Stranger", email="private@home.example")])
    assert labels == ["Stranger"]


# ── content ─────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("title,section,breaking", [
    ("feat(billing): AI usage tab", "features", False),
    ("refactor!: split the store", "refactors", True),
    ("perf: cache the config", "refactors", False),
    ("fix(prep): wipe", "fixes", False),
    ("docs: readme", "maintenance", False),
    ("memory: measure context saturation", "other", False),   # project prefix is not housekeeping
    ("Merge pull request 'x'", "other", False),
])
def test_classify(title, section, breaking):
    assert rel.classify(title) == (section, breaking)


def test_summary_skips_headings_and_collapses_bullets():
    body = "## Summary\n\n- Adds the AI tab\n- Streams live usage\n  over SSE\n- Rates editor\n- Fourth\n\n## Test plan\n- go test"
    assert rel.summarize(body) == "Adds the AI tab; Streams live usage over SSE; Rates editor"


def test_summary_follows_a_colon_into_its_list():
    body = "Seven rule files are quarantined, including:\n\n- Mirai Okiru\n- Mirai Satori\n- Torte\n- Rebirth\n\nMore."
    assert rel.summarize(body) == "Seven rule files are quarantined, including: Mirai Okiru; Mirai Satori; Torte"
    # A colon followed by prose, not a list, keeps just the lead sentence.
    assert rel.summarize("It does two things:\n\nFirst it reads.") == "It does two things:"


def test_summary_redacts_emails_and_truncates():
    s = rel.summarize("Refunds customer bob@example.com. " + "word " * 200, limit=60)
    assert "@" not in s and s.endswith("…") and len(s) <= 61


def test_live_url_only_from_configured_hosts():
    body = "See https://git.example/org/app/pulls/3 and https://app.example.com/billing#ai."
    assert rel.find_live_url(body, CFG["live_hosts"]) == "https://app.example.com/billing#ai"


DIFF = """\
diff --git a/ai_usage.go b/ai_usage.go
--- a/ai_usage.go
+++ b/ai_usage.go
+func (s *aiStore) kick() {
+func aiRangeStart(rng string) time.Time {
-func renamedOld() {
+func renamedOld(extra int) {
diff --git a/ui/billing_ai.go b/ui/billing_ai.go
--- /dev/null
+++ b/ui/billing_ai.go
+function aiLoad(){
+  if (x) {
diff --git a/ai_usage_test.go b/ai_usage_test.go
--- /dev/null
+++ b/ai_usage_test.go
+func TestAIUsage(t *testing.T) {
diff --git a/collectors/agent-usage-ship b/collectors/agent-usage-ship
--- /dev/null
+++ b/collectors/agent-usage-ship
+def import_grok_ledger(ledger):
+class Ledger:
diff --git a/old.py b/old.py
--- a/old.py
+++ /dev/null
-def gone():
diff --git a/install.sh b/install.sh
--- a/install.sh
+++ b/install.sh
+place() {
+  if [[ -e $dest ]]; then
"""


def test_new_functions_from_a_diff():
    assert rel.new_functions(DIFF) == ["kick", "aiRangeStart", "aiLoad", "import_grok_ledger", "Ledger", "place"]


# ── rendering ───────────────────────────────────────────────────────────────

def _changes():
    return [
        rel.Change(forge="f", repo="org/app", title="feat(billing): AI tab", url="https://forge/pr/1",
                   merged_at="2026-09-28T03:00:00Z", sha="m1", number=1, section="features",
                   authors=["Claude"], summary="Adds the tab.", functions=[f"fn{i}" for i in range(12)],
                   live_url="https://app.example.com/billing#ai"),
        rel.Change(forge="f", repo="org/ops", title="docs: note", url="https://forge/c/d1",
                   merged_at="2026-09-28T04:00:00Z", sha="d1abcdef", section="maintenance", authors=["Codex"]),
    ]


def test_markdown_has_links_functions_and_counts():
    md = rel.render_markdown(_changes(), "Release notes · Mon 2026-09-28", "w", "g", [], {"org/app": "https://app"})
    assert "[app #1](https://forge/pr/1)" in md
    assert "`fn9` (+2 more)" in md
    assert "Live: https://app.example.com/billing#ai" in md
    assert "### org/app · https://app" in md
    assert "[ops d1abcde](https://forge/c/d1)" in md and "direct push" in md
    assert md.index("## Features") < md.index("## Maintenance")
    assert "2 changes merged across 2 repos · Claude 1 · Codex 1" in md


def test_partial_is_never_rendered_as_complete():
    md = rel.render_markdown([], "t", "w", "g", ["github.com: repo list: HTTP 502"], {})
    assert "Partial" in md and "HTTP 502" in md
    chat = rel.render_chat([], "t", ["x"], "", "releases/daily/x.md")
    assert "partial" in chat


def test_chat_fits_the_message_limit():
    many = [rel.Change(forge="f", repo="org/app", title=f"fix: thing {i} " + "x" * 80, url=f"https://f/{i}",
                       merged_at="2026-09-28T03:00:00Z", sha=str(i), number=i, section="fixes",
                       authors=["Claude"]) for i in range(200)]
    text = rel.render_chat(many, "t", [], "", "releases/daily/x.md")
    assert len(text) <= rel.CHAT_LIMIT and "more in the notes" in text and text.endswith("in agent-memory")


def test_day_and_week_windows_follow_the_local_calendar():
    tz = dt.timezone(dt.timedelta(hours=9))
    assert rel.day_window(dt.date(2026, 9, 28), tz) == (START, END)
    start, end = rel.week_window(2026, 40, tz)
    assert start == dt.datetime(2026, 9, 27, 15, 0, tzinfo=UTC) and end - start == dt.timedelta(days=7)
    assert rel.parse_week("2026-W40") == (2026, 40)


def test_cmd_writes_markdown_and_json(tmp_path, monkeypatch):
    f = FakeForge("f", ["org/app"], prs={"org/app": [pr(1, "feat: x", "a", body="Adds x.")]})
    monkeypatch.setitem(rel.FORGE_TYPES, "fake", lambda cfg: f)
    (tmp_path / "sources.json").write_text(json.dumps({**CFG, "timezone": "Asia/Tokyo",
                                                       "forges": [{"type": "fake"}]}))
    assert rel.cmd_releases(["daily", "--date", "2026-09-28", "--out", str(tmp_path)]) == 0
    md = (tmp_path / "daily" / "2026-09-28.md").read_text()
    data = json.loads((tmp_path / "daily" / "2026-09-28.json").read_text())
    assert "feat: x" in md and data["changes"][0]["number"] == 1 and data["partial"] is False


def test_post_without_webhook_fails_loud(tmp_path, monkeypatch):
    f = FakeForge("f", [])
    monkeypatch.setitem(rel.FORGE_TYPES, "fake", lambda cfg: f)
    monkeypatch.delenv("GAIUS_RELEASES_WEBHOOK", raising=False)
    (tmp_path / "sources.json").write_text(json.dumps({"forges": [{"type": "fake"}]}))
    assert rel.cmd_releases(["daily", "--date", "2026-09-28", "--out", str(tmp_path), "--post"]) == 1
    assert (tmp_path / "daily" / "2026-09-28.md").exists()
