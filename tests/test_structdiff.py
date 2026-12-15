"""BA-4 structural differ: paths, sizes and sha256 only, never a body.

Pins the three properties the record has to hold before anything consumes it:

  * a changed body is reported as changed, and added / removed / unchanged
    paths land in their own buckets;
  * the serialized record carries no substring of any input body (a marker
    planted in every body, as str, bytes and an on-disk file, never appears);
  * identical snapshots produce an empty change set.

Library only: nothing here is wired into a hook or the CLI.
"""
import hashlib
import json

import pytest

from gaius import structdiff as sd

MARKER = "BA4-UNIQUE-BODY-MARKER-7f3c9e1a"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _before():
    return {
        "docs/a.md": f"alpha line one {MARKER}\nalpha line two\n",
        "docs/b.md": f"bravo stays the same {MARKER}\n",
        "docs/gone.md": f"removed later {MARKER}\n",
    }


def _after():
    return {
        "docs/a.md": f"alpha line one {MARKER}\nalpha line TWO edited\n",
        "docs/b.md": f"bravo stays the same {MARKER}\n",
        "docs/new.md": f"added later {MARKER}\n",
    }


def test_changed_added_removed_unchanged():
    rec = sd.diff(_before(), _after())
    assert [e["path"] for e in rec["changed"]] == ["docs/a.md"]
    assert [e["path"] for e in rec["added"]] == ["docs/new.md"]
    assert [e["path"] for e in rec["removed"]] == ["docs/gone.md"]
    assert [e["path"] for e in rec["unchanged"]] == ["docs/b.md"]
    assert sd.has_changes(rec)

    changed = rec["changed"][0]
    old, new = _before()["docs/a.md"], _after()["docs/a.md"]
    assert changed["before"] == {"size": len(old.encode()), "sha256": _sha(old)}
    assert changed["after"] == {"size": len(new.encode()), "sha256": _sha(new)}


def test_same_size_different_body_is_changed():
    # A size-only compare would call this unchanged; the hash must not.
    rec = sd.diff({"f": "abc"}, {"f": "abd"})
    assert [e["path"] for e in rec["changed"]] == ["f"]
    assert rec["changed"][0]["before"]["size"] == rec["changed"][0]["after"]["size"]


def test_record_never_contains_body_text(tmp_path):
    files = {}
    for name, body in _before().items():
        p = tmp_path / name.replace("/", "_")
        p.write_text(body, encoding="utf-8")
        files[f"disk/{name}"] = p
    before = {**_before(), **files,
              "bin/blob": f"\x00{MARKER}\x01".encode("utf-8")}
    after = _after()
    rec = sd.diff(before, after)
    blob = json.dumps(rec, sort_keys=True)
    assert MARKER not in blob
    assert MARKER not in repr(rec)
    for body in list(_before().values()) + list(_after().values()):
        for line in body.splitlines():
            assert line not in blob
    # Every entry is paths, sizes and hashes and nothing else.
    for bucket in ("added", "removed", "unchanged"):
        for e in rec[bucket]:
            assert set(e) == {"path", "size", "sha256"}
    for e in rec["changed"]:
        assert set(e) == {"path", "before", "after"}
        assert set(e["before"]) == set(e["after"]) == {"size", "sha256"}


def test_snapshot_drops_bodies_immediately(tmp_path):
    p = tmp_path / "f.txt"
    p.write_text(f"on disk {MARKER}\n", encoding="utf-8")
    snap = sd.snapshot({"s": f"text {MARKER}", "b": MARKER.encode(), "p": p})
    assert MARKER not in json.dumps(snap)
    assert snap["p"] == {"size": p.stat().st_size, "sha256": _sha(p.read_text())}
    # A snapshot is itself valid input, so a before taken earlier diffs as-is.
    assert sd.snapshot(snap) == snap


def test_identical_inputs_produce_empty_change_set():
    rec = sd.diff(_before(), _before())
    assert rec["added"] == rec["removed"] == rec["changed"] == []
    assert not sd.has_changes(rec)
    assert [e["path"] for e in rec["unchanged"]] == sorted(_before())


def test_file_snapshot_tracks_an_edit_on_disk(tmp_path):
    p = tmp_path / "conf.yaml"
    p.write_text(f"key: one  # {MARKER}\n", encoding="utf-8")
    before = sd.snapshot({"conf.yaml": p})
    p.write_text(f"key: two  # {MARKER}\n", encoding="utf-8")
    rec = sd.diff(before, {"conf.yaml": p})
    assert [e["path"] for e in rec["changed"]] == ["conf.yaml"]
    assert MARKER not in json.dumps(rec)


def test_missing_file_is_absent_not_unchanged(tmp_path):
    p = tmp_path / "late.txt"
    before = sd.snapshot({"late.txt": p})
    assert before == {}
    p.write_text("now here\n", encoding="utf-8")
    rec = sd.diff(before, {"late.txt": p})
    assert [e["path"] for e in rec["added"]] == ["late.txt"]


def test_malformed_prehashed_entry_is_refused():
    with pytest.raises(ValueError):
        sd.snapshot({"x": {"size": 3, "sha256": "not-a-digest"}})
    with pytest.raises(TypeError):
        sd.snapshot({"x": 42})
