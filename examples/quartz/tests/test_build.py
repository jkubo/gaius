from pathlib import Path
from unittest import TestCase, mock
import os
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import build_demo as demo


class TestBuilder(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = demo.build()

    def test_pinned_git_values_with_no_current_note(self):
        self.assertEqual([n["mentions"] for n in self.data["notes"]], ["previous"])
        self.assertTrue(self.data["candidate"])
        self.assertEqual(self.data["before"]["retry_minutes"], 15)
        self.assertEqual(self.data["now"]["retry_minutes"], 30)
        self.assertEqual(demo.render(self.data), (demo.ROOT / "demo.html").read_text())
        for note in demo.fixture("history.json"):
            self.assertNotIn(note, demo.render(self.data))

    def test_paraphrase_and_distractors(self):
        notes = demo.fixture("history.json")[1:]
        result = demo.build(history=notes)
        self.assertFalse(result["candidate"])
        self.assertEqual(result["counts"], self.data["counts"])
        notes.append("On Quartz the retry window lasts 15 min, then the operator takes over any failed delivery.")
        self.assertTrue(demo.build(history=notes)["candidate"])

    def test_policy_edit_comes_from_git_even_if_memory_is_unchanged(self):
        revisions = demo.fixture("revisions.json")
        revisions["r18"]["retry_minutes"] = 34
        result = demo.build(revisions)
        self.assertEqual(result["now"]["retry_minutes"], 34)
        self.assertEqual(result["base"], self.data["base"])
        self.assertNotEqual(result["head"], self.data["head"])
        revisions["r17"]["retry_minutes"] = 17
        before = demo.build(revisions)
        self.assertEqual(before["before"]["retry_minutes"], 17)
        self.assertFalse(before["candidate"])

    def test_isolated_ingestion_and_inert_text(self):
        with TemporaryDirectory() as home:
            db = Path(home) / "sentinel.db"
            db.write_bytes(b"never touch")
            with mock.patch.dict(os.environ, {"HOME":home, "GAIUS_DB_PATH":str(db)}):
                result = demo.build(history=[])
            self.assertEqual(db.read_bytes(), b"never touch")
            self.assertFalse((Path(home) / ".gaius").exists())
            self.assertFalse(result["candidate"])
        self.assertNotIn("</script><script>unsafe", demo.render({**result, "reason":"</script><script>unsafe"}))
