import unittest
from assurance.gate import validate, escalation

class GateTests(unittest.TestCase):
    def setUp(self):
        self.r = dict(sha="a"*40, ci_sha="a"*40, ci_conclusion="success", functional_diff_verified=True, architecture_updated=True, pr_open=True, author="worker", reviewer="auditor", review_sha="a"*40, review_result="approved")
    def test_pass(self):
        self.assertEqual(validate(self.r), [])
    def test_missing(self):
        self.assertTrue(validate({}))
    def test_stale(self):
        self.assertTrue(validate(self.r, "a"*40))
    def test_each_gate(self):
        for key in self.r:
            with self.subTest(key=key):
                self.assertTrue(validate({**self.r, key: None}))
    def test_self_review(self):
        self.assertTrue(validate({**self.r, "reviewer":"worker"}))
    def test_escalation(self):
        self.assertFalse(escalation(1))
        self.assertTrue(escalation(2))
