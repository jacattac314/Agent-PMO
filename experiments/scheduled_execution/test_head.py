"""Check whether a verification receipt refers to the exact expected commit."""
import re
import unittest


def exact_head(expected: str, observed: str) -> bool:
    """Reject abbreviated, malformed, or mismatched Git SHA-1 receipts."""
    return bool(re.fullmatch(r"[0-9a-f]{40}", expected) and expected == observed)


class ExactHeadTests(unittest.TestCase):
    def test_match(self):
        self.assertTrue(exact_head("a" * 40, "a" * 40))

    def test_mismatch(self):
        self.assertFalse(exact_head("a" * 40, "b" * 40))

    def test_abbreviation(self):
        self.assertFalse(exact_head("a" * 7, "a" * 7))

    def test_invalid(self):
        self.assertFalse(exact_head("z" * 40, "z" * 40))
