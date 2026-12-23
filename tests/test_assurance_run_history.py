import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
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
    def test_same_second_order(self):
        t=lambda us:self.now.replace(microsecond=us)
        self.h.record('9',t(100000),False,'e'); self.h.record('8',t(200000),False,'e'); self.h.record('10',t(900000),True,'e')
        s=self.h.summary(t(999999)); self.assertEqual((s['consecutive_incomplete'],s['escalate']),(0,False))
    def test_same_instant_uses_recording_order(self):
        self.h.record('z',self.now,False,'e'); self.h.record('a',self.now,True,'e')
        self.assertEqual(self.h.summary(self.now)['consecutive_incomplete'],0)
    def test_subsecond_conflict(self):
        self.h.record('1',self.now,False,'e')
        self.assertRaises(ValueError,self.h.record,'1',self.now.replace(microsecond=1),False,'e')
    def test_subsecond_future_excluded(self):
        self.h.record('1',self.now.replace(microsecond=1),False,'e'); self.assertEqual(self.h.summary(self.now)['total'],0)
    def test_same_instant_other_zone_is_replay(self):
        self.assertTrue(self.add(1)); other=self.now.astimezone(timezone(timedelta(hours=-6)))
        self.assertFalse(self.h.record('1',other,False,'evidence:1'))
    def test_upgrades_whole_second_file_once(self):
        old=Path(self.tmp.name)/'old.db'; db=sqlite3.connect(old)
        db.execute('CREATE TABLE runs (id TEXT PRIMARY KEY, ts INTEGER NOT NULL, passed INTEGER NOT NULL CHECK(passed IN (0,1)), evidence TEXT NOT NULL)')
        db.execute('INSERT INTO runs VALUES (?,?,?,?)',('1',int(self.now.timestamp()),1,'e')); db.commit(); db.close()
        for _ in range(2):
            h=RunHistory(old); self.assertEqual(h.summary(self.now)['passes'],1); self.assertFalse(h.record('1',self.now,True,'e'))
    def test_parallel_writers(self):
        with ThreadPoolExecutor(8) as pool:
            results=list(pool.map(lambda i:RunHistory(self.path).record(str(i),self.now,False,'e'),range(40)))
        self.assertTrue(all(results)); self.assertEqual(self.h.summary(self.now)['total'],40)
