"""Exercise inject's startup, storage, privacy and semantic fallback boundaries."""

import io
import sqlite3
import struct
import sys
from contextlib import closing

import pytest

from gaius import _core, embed, facts, kg, landscape as injection, telemetry


@pytest.fixture
def isolated(tmp_path, monkeypatch):
    path = tmp_path / "facts.db"
    monkeypatch.setattr(_core, "DB_PATH", path)
    monkeypatch.setattr(facts, "HAS_SQLITE_VEC", False)
    monkeypatch.setattr(injection, "HAS_SQLITE_VEC", False)
    monkeypatch.setattr(injection, "MEMORY_DIR", tmp_path)
    monkeypatch.setattr(injection, "load_domain_stats", lambda: {})
    monkeypatch.setenv("GAIUS_HANDOFF_DIR", str(tmp_path / "handoffs"))
    for name in ("log_prompt_event", "log_skill_injection", "log_injection_fact"):
        monkeypatch.setattr(telemetry, name, lambda *args, **kwargs: None)
    return path


def test_cli_skills_only_skips_db_but_prints_skills(isolated, monkeypatch, capsys):
    loads = []

    def skills():
        loads.append(1)
        return [dict(name="base", body="startup instructions", gate="always", tokens=6, fm={})]

    monkeypatch.setattr(injection, "load_skills", skills)
    monkeypatch.setattr(sys, "argv", ["gaius", "inject", "--budget", "1", "--skills-budget",
                                     "2500", "--no-semantic", "--format", "plain"])
    _core.main()
    assert "startup instructions" in capsys.readouterr().out
    assert len(loads) == 1
    assert not isolated.exists()


def test_prompt_on_clean_install_and_legacy_db(isolated):
    assert not isolated.exists()
    injection.cmd_inject(["--budget", "2000", "--no-always-skills", "--no-semantic",
                          "--task", "warm start"])
    assert isolated.exists()
    with closing(sqlite3.connect(isolated)) as db:
        db.execute("INSERT INTO facts (domain, fact_key, fact_text) VALUES ('ops','old','known')")
        db.execute("ALTER TABLE facts DROP COLUMN human_reviewed_at")
        db.commit()
    with closing(facts.init_db(retrieval=True)) as db:
        rows = injection._corpus_entries(db, None, None)
    assert len(rows) == 1
    assert rows[0]["fact"]["fact_text"] == "known"
    assert rows[0]["fact"]["human_reviewed_at"] is None


def test_prompt_does_not_wait_for_a_writer(isolated):
    with closing(facts.init_db()) as writer:
        writer.execute("BEGIN IMMEDIATE")
        writer.execute("INSERT INTO facts (domain, fact_key, fact_text) VALUES ('ops','new','pending')")
        with closing(facts.init_db(retrieval=True)) as reader:
            assert reader.execute("PRAGMA busy_timeout").fetchone()[0] <= 100
            assert injection._corpus_entries(reader, None, None) == []
            assert reader.total_changes == 0


def _vector(value):
    return [value] + [0.0] * (injection._EMBED_DIM - 1)


def _blob(value):
    return struct.pack(f"{injection._EMBED_DIM}f", *_vector(value))


def test_semantic_gate_keeps_chunk_max_and_distinguishes_zero_from_missing(
        isolated, monkeypatch, capsys):
    monkeypatch.setattr(injection, "HAS_SQLITE_VEC", True)
    monkeypatch.setattr(injection, "INJECT_MIN_PRIORITY", 0)
    calls = []
    monkeypatch.setattr(injection, "_embed_via_daemon", lambda text: calls.append(text) or _vector(1))
    monkeypatch.setattr(injection, "load_skills", lambda: pytest.fail("unneeded skill scan"))
    with closing(facts.init_db()) as db:
        db.execute("CREATE TABLE fact_embeddings (fact_id INTEGER, embedding BLOB)")
        db.executemany(
            "INSERT INTO facts (id, domain, fact_key, fact_text) VALUES (?, 'ops', ?, ?)",
            [(i, key, f"widget queue {key}") for i, key in
             enumerate(("relevant", "orthogonal", "unindexed", "broken"), 1)])
        db.executemany("INSERT INTO fact_embeddings VALUES (?, ?)", [
            (1, _blob(0.1)), (1, _blob(0.8)), (1, _blob(0.2)),
            (2, _blob(0.0)), (4, _blob(float("nan"))), (4, b"corrupt"),
        ])
        db.commit()
        assert injection._fact_similarities(db, _vector(1)) == pytest.approx(
            {"relevant": 0.8, "orthogonal": 0.0})
    injection.cmd_inject(["--budget", "2000", "--no-always-skills", "--task", "widget queue"])
    printed = capsys.readouterr().out
    assert "widget queue relevant" in printed
    assert "widget queue orthogonal" not in printed
    assert "widget queue unindexed" in printed and "widget queue broken" in printed
    assert calls == ["widget queue"]


@pytest.mark.parametrize("response", [None, 1, "x" * injection._EMBED_DIM, [0.5], _vector(float("nan"))])
def test_unavailable_or_malformed_daemon_never_cold_starts_a_model(
        isolated, monkeypatch, capsys, response):
    monkeypatch.setattr(embed, "_embed_text", lambda text: pytest.fail("cold model load"))
    monkeypatch.setattr(injection, "_embed_via_daemon", lambda text: response)
    monkeypatch.setattr(injection, "INJECT_MIN_PRIORITY", 0)
    with closing(facts.init_db()) as db:
        db.execute("INSERT INTO facts (domain, fact_key, fact_text) VALUES ('ops','key','widget fallback')")
        db.commit()
    injection.cmd_inject(["--budget", "2000", "--no-always-skills", "--task", "widget"])
    printed = capsys.readouterr()
    assert "widget fallback" in printed.out
    assert "keyword-only" in printed.err


def test_graph_and_bootstrap_cannot_resurrect_filtered_rows(isolated, monkeypatch, capsys):
    monkeypatch.setattr(injection, "tag_domains", lambda text: ["ops"])
    monkeypatch.setattr(kg, "entity_expand_facts",
                        lambda *args, **kwargs: [{"fact_id": i} for i in range(1, 7)])
    with closing(facts.init_db()) as db:
        db.executemany(
            "INSERT INTO facts (domain, fact_key, fact_text, review_state, outcome, tombstoned_at) "
            "VALUES (?, ?, ?, ?, ?, ?)", [
                ("ops", "ok", "accepted record", "auto", None, None),
                ("ops", "bad", "rejected record", "rejected", None, None),
                ("ops", "no", "denied record", "auto", "rejected", None),
                ("ops", "old", "expired record", "auto", None, "2024-01-01"),
                ("ops", "private", "private record " + "x" * 4000 + " sk-" + "T" * 30, "auto", None, None),
                ("other", "outside", "outside record", "auto", None, None),
            ])
        db.commit()
    injection.cmd_inject(["--budget", "1", "--domain", "ops", "--task", "unrelated",
                          "--no-always-skills", "--no-semantic"])
    printed = capsys.readouterr()
    assert "BOOTSTRAP" in printed.out and "accepted record" in printed.out
    assert all(f"{key} record" not in printed.out
               for key in ("rejected", "denied", "expired", "private", "outside"))
    assert "excluded 1 fact" in printed.err


@pytest.mark.parametrize("via_skill", [False, True])
def test_secret_query_stops_before_embedding_or_printing(isolated, monkeypatch, capsys, via_skill):
    value = "sk-" + "T" * 30
    monkeypatch.setattr(injection, "_embed_via_daemon", lambda text: pytest.fail("unsafe query"))
    monkeypatch.setattr(injection, "load_skills", lambda: [dict(name="example", fm={"description": value})])
    query = ["--task-skill", "example"] if via_skill else ["--task", value]
    injection.cmd_inject(["--budget", "2000", *query])
    printed = capsys.readouterr()
    assert printed.out == "" and value not in printed.err and "excluded" in printed.err
    assert not isolated.exists()


def test_hook_header_and_memory_do_not_disclose_secrets(isolated, monkeypatch, capsys):
    prompt = "widget query in hook"
    seen = []
    monkeypatch.setenv("GAIUS_HOOK_ACTIVE", "1")
    monkeypatch.setattr(injection, "_embed_via_daemon", lambda text: seen.append(text) or _vector(1))
    feedback = isolated.parent / "feedback"
    feedback.mkdir()
    (feedback / "good.md").write_text("widget widget instruction")
    (feedback / "bad.md").write_text("widget leaked " + "x" * 4000 + " sk-" + "T" * 30)
    injection.cmd_inject(["--budget", "2000", "--no-always-skills", "--task", prompt])
    printed = capsys.readouterr().out
    assert "widget widget instruction" in printed
    assert prompt not in printed and "leaked" not in printed
    assert len(seen) == 2 and seen[0] == prompt and "leaked" not in seen[1]

def test_stdin_keeps_prompt_out_of_output_and_handles_empty_input(isolated, monkeypatch, capsys):
    prompt = "widget queue details"
    calls = []
    monkeypatch.setattr(injection, "_embed_via_daemon", lambda text: calls.append(text) or None)
    monkeypatch.setattr(injection, "INJECT_MIN_PRIORITY", 0)
    for value in ("", "   ", "sk-" + "T" * 28):
        monkeypatch.setattr(sys, "stdin", io.StringIO(value))
        injection.cmd_inject(["--budget", "2000", "--task-stdin"])
        assert capsys.readouterr().out == "" and not isolated.exists() and calls == []
    with closing(facts.init_db()) as db:
        db.execute("INSERT INTO facts (domain, fact_key, fact_text) VALUES ('ops','key','widget memo')")
        db.commit()
    monkeypatch.setattr(sys, "stdin", io.StringIO(prompt))
    injection.cmd_inject(["--budget", "2000", "--no-always-skills", "--task-stdin"])
    printed = capsys.readouterr().out
    assert "widget memo" in printed and prompt not in printed and calls == [prompt]


def test_memory_vector_hit_still_screens_full_current_file_and_backfills(isolated, monkeypatch, capsys):
    # All four excerpts are in the local embedding cache. The highest ranking
    # file acquired sensitive content beyond the cached excerpt after indexing.
    feedback = isolated.parent / "feedback"
    feedback.mkdir()
    for i in range(4):
        body = "widget " * (12 if i == 0 else 4) + f"guide-{i} " + "w" * 800
        (feedback / f"file-{i}.md").write_text(body + (" sensitive-tail" if i == 0 else ""))
    (feedback / "last.md").write_text("HARD GATE widget always included")
    monkeypatch.setattr(injection, "has_credential", lambda s: "sensitive-tail" in s)
    calls = []
    monkeypatch.setattr(injection, "_daemon_embedding", lambda s: calls.append(s) or _vector(1))

    class Hits(dict):
        def get(self, key, default=None):
            return _vector(1)

    monkeypatch.setattr(injection, "_mem_embed_cache_load", Hits)
    injection.cmd_inject(["--budget", "12000", "--task", "widget", "--no-always-skills"])
    output = capsys.readouterr().out
    assert calls == ["widget"]
    assert "guide-0" not in output and "sensitive-tail" not in output
    assert all(f"guide-{i}" in output for i in (1, 2, 3))
    assert "always included" in output
