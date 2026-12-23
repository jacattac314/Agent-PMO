import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
from datetime import datetime, timezone, timedelta
from assurance.run_history import RunHistory

class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp=TemporaryDirectory(); self.addCleanup(self.tmp.cleanup)
        self.path=Path(self.tmp.name)/'runs.db'; self.h=RunHistory(self.path)
        self.now=datetime(2026,12,22,tzinfo=timezone.utc)
    def add(self,i,passed=False,offset=0):
        return self.h.record(str(i),self.now+timedelta(seconds=offset),passed,'evidence:'+str(i))
    def test_restart(self):
        self.add(1); self.assertEqual(RunHistory(self.path).summary(self.now)['total'],1)
    def test_duplicate(self):
        self.assertTrue(self.add(1)); self.assertFalse(self.add(1)); self.assertEqual(self.h.summary(self.now)['total'],1)
    def test_conflict(self):
        self.add(1); self.assertRaises(ValueError,self.add,1,True)
    def test_escalation(self):
        self.add(1,offset=-2); self.add(2,offset=-1); self.assertTrue(self.h.summary(self.now)['escalate'])
    def test_reset(self):
        self.add(1,offset=-2); self.add(2,offset=-1); self.add(3,True); self.assertEqual(self.h.summary(self.now)['consecutive_incomplete'],0)
    def test_window(self):
        self.add(1,offset=-86400); self.add(2,True); self.add(3,offset=1); self.assertEqual(self.h.summary(self.now)['rate'],1)
    def test_naive(self):
        self.assertRaises(ValueError,self.h.record,'x',self.now.replace(tzinfo=None),False,'e')
    def test_empty(self):
        self.assertIsNone(self.h.summary(self.now)['rate'])
