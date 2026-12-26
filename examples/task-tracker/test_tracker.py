import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from tracker import TaskStore

SCRIPT = Path(__file__).with_name("tracker.py")


class TrackerTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "tasks.json"


class TaskStoreTests(TrackerTestCase):
    def test_add_and_complete_survive_reload(self):
        store = TaskStore(self.path)
        first = store.add("Ship Hermes", "high")
        store.add("Write docs")
        store.complete(first["id"])
        self.assertEqual(
            TaskStore(self.path).tasks,
            [
                {"id": 1, "title": "Ship Hermes", "priority": "high", "done": True},
                {"id": 2, "title": "Write docs", "priority": "med", "done": False},
            ],
        )

    def test_priority_is_case_insensitive(self):
        store = TaskStore(self.path)
        store.add("Fix auth", "High")
        store.add("Write docs", "low")
        self.assertEqual([t["title"] for t in store.filter_by_priority("HIGH")], ["Fix auth"])

    def test_invalid_input_is_rejected_without_saving(self):
        store = TaskStore(self.path)
        for title, priority in (("  ", "med"), ("Task", "urgent")):
            with self.subTest(title=title, priority=priority), self.assertRaises(ValueError):
                store.add(title, priority)
        with self.assertRaises(ValueError):
            store.filter_by_priority("urgent")
        self.assertFalse(self.path.exists())

    def test_completing_unknown_task_raises(self):
        with self.assertRaises(KeyError):
            TaskStore(self.path).complete(99)

    def test_corrupt_file_is_reported_and_left_untouched(self):
        for content in ("{not json", '{"tasks": []}', '[{"id": 1}]'):
            with self.subTest(content=content):
                self.path.write_text(content, encoding="utf-8")
                with self.assertRaises(ValueError):
                    TaskStore(self.path)
                self.assertEqual(self.path.read_text(encoding="utf-8"), content)


class CliTests(TrackerTestCase):
    def run_cli(self, *args):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--file", str(self.path), *args],
            capture_output=True,
            text=True,
        )

    def test_add_done_and_filtered_list(self):
        self.assertEqual(self.run_cli("add", "Fix auth", "--priority", "HIGH").returncode, 0)
        self.assertEqual(self.run_cli("add", "Write docs").returncode, 0)
        self.assertEqual(self.run_cli("done", "1").returncode, 0)
        result = self.run_cli("list", "--priority", "high")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "1 [x] (high) Fix auth\n")
        self.assertEqual(len(json.loads(self.path.read_text(encoding="utf-8"))), 2)

    def test_errors_exit_nonzero_without_traceback(self):
        for args in (("done", "99"), ("add", " "), ("list", "--priority", "urgent")):
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, 1)
                self.assertTrue(result.stderr.startswith("error: "), result.stderr)
                self.assertNotIn("Traceback", result.stderr)


if __name__ == "__main__":
    unittest.main()
