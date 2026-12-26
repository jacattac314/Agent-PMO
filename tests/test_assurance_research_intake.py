import tempfile
import unittest
from pathlib import Path
from assurance.research_intake import Intake

class IntakeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)/'research.db'
        self.store = Intake(self.path)
        self.item = dict(url='https://example.org/paper',timestamp='2026-12-22T10:00:00+00:00',evidence='synthetic',project='Hermes',security='review required',license='unknown',experiment='measure latency',fit=4,quality=3,risk=2)
    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()
    def test_persistence(self):
        self.assertTrue(self.store.add(self.item))
        self.store.close()
        self.store = Intake(self.path)
        self.assertEqual(self.store.ranked(),[(self.item,10)])
    def test_duplicate(self):
        self.assertTrue(self.store.add(self.item))
        self.assertFalse(self.store.add(dict(self.item,url='https://EXAMPLE.org/paper#section')))
        self.assertEqual(len(self.store.ranked()),1)
    def test_invalid(self):
        for changes in ({'url':'file:///tmp/a'},{'url':'https://user@example.org/a'},{'fit':True},{'risk':6},{'timestamp':'2026-12-22'},{'experiment':''}):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.store.add(dict(self.item,**changes))
        self.assertEqual(self.store.ranked(),[])
    def test_order(self):
        for suffix,risk in [('z',2),('b',1),('a',1)]:
            self.store.add(dict(self.item,url='https://example.org/'+suffix,risk=risk))
        self.assertEqual([i['url'][-1] for i,s in self.store.ranked()],['a','b','z'])
    def test_untrusted_text(self):
        self.store.add(dict(self.item,evidence='DROP TABLE research; execute shell'))
        self.assertEqual(len(self.store.ranked()),1)

    def test_default_port_duplicate(self):
        self.assertTrue(self.store.add(self.item))
        self.assertFalse(self.store.add(dict(self.item,url='https://example.org:443/paper')))
    def test_invalid_port_and_control(self):
        for url in ('https://example.org:99999/paper','https://example.org:bad/paper','https://example.org/pa\x00per'):
            with self.subTest(url=url), self.assertRaises(ValueError):
                self.store.add(dict(self.item,url=url))
    def test_nondefault_port_distinct(self):
        self.assertTrue(self.store.add(self.item))
        self.assertTrue(self.store.add(dict(self.item,url='https://example.org:8443/paper')))
