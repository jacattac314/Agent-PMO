import unittest

from probe import Receipt, STAGES, diagnose


def passes():
    return [Receipt(stage, "pass", "a" * 40 if i >= 2 else f"receipt-{i}") for i, stage in enumerate(STAGES)]


class ProbeTests(unittest.TestCase):
    def test_all_stages(self):
        self.assertTrue(diagnose(passes()).passed)

    def test_missing_first_stage_stops(self):
        self.assertEqual(diagnose(passes()[1:]).first_blocked_stage, STAGES[0])

    def test_python_failure_precedes_later_write(self):
        receipts = passes()
        receipts[1] = Receipt(STAGES[1], "failed", "runner unavailable")
        result = diagnose(receipts)
        self.assertFalse(result.passed)
        self.assertEqual(result.first_blocked_stage, STAGES[1])
        self.assertEqual(result.reason, "runner unavailable")

    def test_blank_evidence_is_not_pass(self):
        receipts = passes()
        receipts[2] = Receipt(STAGES[2], "pass", "  ")
        self.assertEqual(diagnose(receipts).first_blocked_stage, STAGES[2])

    def test_readback_required(self):
        self.assertEqual(diagnose(passes()[:-1]).first_blocked_stage, STAGES[-1])

    def test_out_of_order_receipts(self):
        self.assertTrue(diagnose(list(reversed(passes()))).passed)

    def test_duplicate_rejected(self):
        with self.assertRaises(ValueError):
            diagnose(passes() + [passes()[0]])

    def test_unknown_stage_rejected(self):
        with self.assertRaises(ValueError):
            diagnose([Receipt("unexpected", "pass", "something")])

    def test_invalid_state_rejected(self):
        with self.assertRaises(ValueError):
            diagnose([Receipt(STAGES[0], "maybe", "something")])

    def test_nonstring_evidence_rejected(self):
        with self.assertRaises(ValueError):
            diagnose([Receipt(STAGES[0], "pass", None)])

    def test_missing_state_fails_even_with_text(self):
        self.assertFalse(diagnose([Receipt(STAGES[0], "missing", "claimed")]).passed)


if __name__ == "__main__":
    unittest.main()
