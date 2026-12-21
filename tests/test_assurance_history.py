import tempfile
import unittest
from pathlib import Path
from assurance.history import record

class HistoryTests(unittest.TestCase):
    def test_restart_duplicate_reset(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/"history.db"
            self.assertEqual(record(p,"2026-12-21T20:00Z",False),(1,False))
            self.assertEqual(record(p,"2026-12-21T20:00Z",True),(1,False))
            self.assertEqual(record(p,"2026-12-21T21:00Z",False),(2,True))
            self.assertEqual(record(p,"2026-12-21T22:00Z",True),(0,False))
    def test_invalid(self):
        with self.assertRaises(ValueError):
            record(":memory:","bad",False)
        with self.assertRaises(ValueError):
            record(":memory:","2026-12-21T20:00Z",1)

    def test_missing_hour(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d)/"history.db"
            record(p,"2026-12-21T20:00Z",True)
            self.assertEqual(record(p,"2026-12-21T22:00Z",False),(2,True))
