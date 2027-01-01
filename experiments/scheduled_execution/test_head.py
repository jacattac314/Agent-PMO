"""Verify exact commit matching through the receipt diagnosis."""
import unittest
from probe import Receipt, STAGES, diagnose


class ExactHeadTests(unittest.TestCase):
    def check(self, expected, observed):
        receipts = [Receipt(STAGES[0], "pass", "read"), Receipt(STAGES[1], "pass", "python"), Receipt(STAGES[2], "pass", expected), Receipt(STAGES[3], "pass", observed)]
        return diagnose(receipts)

    def test_match(self):
        self.assertTrue(self.check("a" * 40, "a" * 40).passed)

    def test_mismatch(self):
        self.assertEqual(self.check("a" * 40, "b" * 40).first_blocked_stage, STAGES[3])

    def test_abbreviation(self):
        self.assertFalse(self.check("a" * 7, "a" * 7).passed)

    def test_invalid(self):
        self.assertFalse(self.check("z" * 40, "z" * 40).passed)

    def test_missing(self):
        self.assertFalse(self.check("a" * 40, "").passed)
