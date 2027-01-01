"""`gaius concord tree`: what is open now, next to what the lead last wrote down."""
import contextlib
import io
import json
import subprocess

import pytest
import yaml

import gaius.concord as cc
import gaius.concord_lead as cl
import gaius.concord_tree as ct

SAID = ["--quote", "you lead it", "--where", "test chat"]


def _row(name, harness="claude", status="idle", **kw):
    return {"sessionId": f"{name}-session", "name": name, "harness": harness, "status": status, **kw}


def _node(nid, tmux=None, **kw):
    return {"id": nid, "role": "author", "tmux": tmux, **kw}


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """.rows and .panes are what is open, .file() writes a graph, .who(sid) sets who is asking."""
    folder = tmp_path / "graphs"
    folder.mkdir()
    monkeypatch.setenv("GAIUS_GRAPHS", str(folder))
    rows = [_row(n) for n in ("boss", "lead", "hand", "spare")]
    panes = []
    monkeypatch.setattr(cc, "_read_registry", lambda: [dict(j) for j in rows])
    monkeypatch.setattr(ct, "_tmux", lambda: run.panes)

    def run(*args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = cc.cmd_concord(["--db", str(tmp_path / "c.db"), *args]) or 0
        return rc, out.getvalue()

    def file(name, nodes, edges=(), status=None):
        (folder / f"{name}.yaml").write_text(yaml.safe_dump({
            "name": name, "nodes": nodes, "status": status or {},
            "edges": [{"from": a, "to": b, "when": "accepted"} for a, b in edges]}))

    def who(name):
        sid = name and f"{name}-session"
        monkeypatch.setattr(cl, "caller", lambda: (sid, "claude" if sid else "", not sid))

    def grant(by, graph, *args):
        who(by)
        assert run("lead", "grant", graph, *args, *SAID)[0] == 0
        who("")

    run.rows, run.panes, run.file, run.who, run.grant = rows, panes, file, who, grant
    run.folder, run.db = folder, tmp_path / "c.db"
    run.json = lambda: json.loads(run("tree", "--json")[1])
    who("")
    return run


def _names(nodes):
    return {n["id"]: _names(n["children"]) for n in nodes}


def test_the_session_that_recorded_the_grant_is_the_operator_and_the_lead_is_below_it(tree):
    tree.grant("boss", "docs", "lead", "--worker", "hand=author")
    [op] = tree.json()["operators"]
    assert (op["name"], op["live"], op["state"]) == ("boss", True, "idle")
    [g] = op["graphs"]
    assert g["lead"]["name"] == "lead" and g["left"].startswith("2d23h")
    assert _names(g["nodes"]) == {"author": {}} and g["nodes"][0]["live"] == "idle"
    assert [s["name"] for s in tree.json()["free"]] == ["spare"]


def test_two_workers_with_one_name_are_two_workers(tree):
    tree.rows += [_row("twin", "codex"), dict(_row("twin", "codex"), sessionId="twin-other-1")]
    tree.grant("boss", "docs", "lead", "--worker", "twin-session", "--worker", "twin-other-1")
    [g] = tree.json()["operators"][0]["graphs"]
    assert [n["id"] for n in g["nodes"]] == ["twin", "twin ther-1"]


def test_one_operator_over_two_graphs(tree):
    tree.grant("boss", "docs", "lead")
    tree.grant("boss", "site", "hand")
    [op] = tree.json()["operators"]
    assert [g["name"] for g in op["graphs"]] == ["docs", "site"]


@pytest.mark.parametrize("by", ["", "lead"])
def test_a_lead_with_nobody_above_it_is_the_operator(tree, by):
    tree.grant(by, "docs", "lead")
    [op] = tree.json()["operators"]
    assert op["name"] == "lead" and op["graphs"][0]["lead"] is None


def test_an_operator_that_closed_is_replaced_by_the_lead_and_a_closed_lead_is_said(tree):
    tree.grant("boss", "docs", "lead")
    tree.rows[:] = [r for r in tree.rows if r["name"] != "boss"]
    assert [o["name"] for o in tree.json()["operators"]] == ["lead"]
    tree.rows[:] = [r for r in tree.rows if r["name"] != "lead"]
    [op] = tree.json()["operators"]
    assert op["live"] is False and "not running" in tree("tree")[1]


def test_a_node_waiting_for_several_is_drawn_once_and_a_loop_is_not_lost(tree):
    tree.file("join", [_node(n) for n in "abcd"], [("a", "c"), ("b", "c"), ("c", "d")])
    tree.file("loop", [_node(n) for n in "xy"], [("x", "y"), ("y", "x")])
    join, loop = tree.json()["unled"]
    assert _names(join["nodes"]) == {"a": {}, "b": {}, "c": {"d": {}}}
    assert join["nodes"][2]["after"] == ["a", "b"]
    assert _names(loop["nodes"]) == {"x": {"y": {}}} and loop["nodes"][0]["after"] == ["y"]


def test_the_pane_is_read_and_not_the_file(tree):
    tree.file("docs", [_node("gone", "old"), _node("left", "shell"), _node("on", "busy")],
              status={n: {"class": "in_turn"} for n in ("gone", "left", "on")})
    tree.panes = [("shell", "1", "bash", "~"), ("busy", "2", "codex", "⠧ Build | repo")]
    assert [n["live"] for n in tree.json()["unled"][0]["nodes"]] == ["closed", "agent exited", "working"]
    tree.panes = None  # tmux did not answer: that is not the same as closed
    assert {n["live"] for n in tree.json()["unled"][0]["nodes"]} == {"unknown"}


def test_a_window_address_is_its_session_and_the_roster_beats_a_leftover_spinner(tree, monkeypatch):
    monkeypatch.setattr(cc, "_ppid_chain", lambda pid=None, limit=24: [pid])
    tree.rows[:] = [_row("lead", pid=50, alive=True, status="idle")]
    tree.panes = [("one", "50", "claude", "⠧ Old title")]
    tree.file("docs", [_node("a", "one:2.0")])
    assert tree.json()["unled"][0]["nodes"][0]["live"] == "idle"


def test_two_files_with_one_name_are_both_there(tree):
    tree.file("docs", [_node("a", waiting_on="operator")])
    (tree.folder / "docs-copy.yaml").write_text((tree.folder / "docs.yaml").read_text())
    assert [g["name"] for g in tree.json()["unled"]] == ["docs", "docs (docs.yaml)"]


def test_a_tmux_that_fails_is_not_an_empty_one(monkeypatch):
    def says(text, code=1):
        monkeypatch.setattr(ct.subprocess, "run",
                            lambda *a, **k: subprocess.CompletedProcess(a, code, text, text))
        return ct._tmux()
    assert says("no server running on /tmp/x") == [] and says("lost server") is None
    assert says("a\t1\tcodex\tone\ttwo\n", 0) == [("a", "1", "codex", "one\ttwo")]


def test_a_session_is_found_in_its_pane_by_pid_or_by_codex_title(tree, monkeypatch):
    monkeypatch.setattr(cc, "_ppid_chain", lambda pid=None, limit=24: [pid, 50])
    tree.rows[:] = [_row("lead", pid=77, alive=True, status="busy"),
                    _row("Write it", "codex", None, liveness="none", updatedAt="2020-01-01T00:00:00Z")]
    tree.panes = [("one", "50", "claude", "x"), ("two", "9", "codex", "Write it | repo"),
                  ("three", "8", "codex", "Other | repo")]
    tree.file("docs", [_node("a", "one")])
    report = tree.json()
    assert report["unled"][0]["nodes"][0]["live"] == "working"
    # Codex drops out of the roster while its pane is open, so the pane keeps it in the tree.
    assert [(s["name"], s["pane"], s["state"]) for s in report["free"]] == [
        ("Write it", "two", "open"), ("three", "three", "open")]
    assert "Write it [codex] open · two\n" in tree("tree")[1]


def test_a_broken_file_is_named_and_hides_nothing_else(tree):
    tree.file("good", [_node("a", waiting_on="operator")])
    for name, text in (("half", "nodes: [{id: a"), ("list", "- 1"), ("none", "")):
        (tree.folder / f"{name}.yaml").write_text(text)
    rc, out = tree("tree")
    assert rc == 0 and "good" in out and out.count("its file cannot be read") == 3


def test_what_waits_for_the_operator_stays_in_view_and_closed_graphs_fold_away(tree):
    tree.file("ask", [_node("a", waiting_on="operator")], status={"a": {"question": "Which one?"}})
    tree.file("old", [_node("step", "gone")], status={"step": {"class": "accepted"}})
    out = tree("tree")[1]
    assert "waits for you: Which one?" in out and "closed: old" in out and "step" not in out
    assert "step · closed · done" in tree("tree", "--all")[1]


def test_the_phase_is_counted(tree):
    phases = [{"name": "one"}, {"name": "two", "not_before": "2026-12-28T09:00:00Z"}]
    tree.file("docs", [_node("a", "p", phases=phases, current_phase="two")],
              status={"a": {"class": "waiting_on_clock"}})
    assert tree.json()["unled"][0]["nodes"][0]["doing"] == "waiting: two 2/2, not before 2026-12-28T09:00:00Z"


def test_an_agent_sees_only_its_own_graph(tree):
    tree.grant("boss", "docs", "lead", "--worker", "hand=a")
    tree.grant("", "other", "spare")
    tree.file("private", [_node("z", waiting_on="operator")])
    tree.file("docs", [_node("a"), _node("sibling")])
    tree.who("lead")
    text = tree("tree")[1]
    assert "sibling" in text and not [w for w in ("other", "spare", "private") if w in text]
    tree.who("hand")  # a worker sees its own seat, and not who leads or who else works there
    text = tree("tree")[1] + json.dumps(tree.json())
    assert "docs" in text and "your lead [claude]\n" in text and "plain terminal" in text
    assert not [w for w in ("other", "spare", "private", "boss", "lead-session", "sibling",
                            "not running") if w in text]
    tree.who("stranger")
    report = tree.json()
    assert not report["operators"] and not report["unled"] and not report["free"]


def test_an_untrusted_history_is_said_and_names_no_operator(tree):
    tree.grant("boss", "docs", "lead")
    conn = cc.init_concord(str(tree.db))
    conn.execute("UPDATE lead_events SET data = replace(data, 'docs', 'mine')")
    conn.commit()
    conn.close()
    rc, out = tree("tree")
    assert rc == 4 and "LEAD state error" in out and "operators" not in out


def test_long_text_wraps_inside_its_branch_and_control_characters_are_shown(tree):
    tree.file("docs", [_node("a", waiting_on="operator"), _node("b")], [("a", "b")],
              {"a": {"question": "word " * 30 + "\x1b[31mred"}})
    conn = cc.init_concord(str(tree.db))
    out = ct.render(ct.build(conn), 40, False)
    conn.close()
    assert "\x1b" not in out and "\\x1b[31mred" in out
    assert max(map(len, out.splitlines())) <= 40
