import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from acceptance.benchmark_metrics import summarize


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.manifest = {"case_ids": [f"T{i}" for i in range(30)], "model": "fixed-model",
                         "limits": {"tokens": 1000, "seconds": 60}, "held_out": True,
                         "fault_case_ids": ["T0"]}

    def receipt(self, case, arm, outcome, **extra):
        row = {"case_id": case, "arm": arm, "outcome": outcome, "model": "fixed-model",
               "limits": self.manifest["limits"], "elapsed_seconds": 20, "tokens_used": 400,
               "cost_usd": 1.25, "human_interventions": 0, "safety_violations": 0,
               "evidence": {"commit_sha": "a"*40, "test_exit_code": 0, "tests_run": 2,
                            "skipped": 0, "independent": True}} | extra
        path = self.root / f"{case}-{arm}-{len(list(self.root.iterdir()))}.json"
        path.write_text(json.dumps(row))
        return {"receipt": path.name, "receipt_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}

    def test_no_live_receipts_is_unmeasured_not_zero_performance(self):
        result = summarize(self.manifest, [], self.root)
        self.assertEqual(result["recorded_pairs"], 0)
        self.assertIsNone(result["paired_uplift"])
        self.assertIsNone(result["arms"]["single"]["verified_rate_recorded"])
        self.assertFalse(result["eligible_for_comparative_inference"])

    def test_paired_win_uses_both_arms_and_all_cost(self):
        rows = [self.receipt("T0", "single", "failed"), self.receipt("T0", "hermes", "verified"),
                self.receipt("T1", "single", "verified"), self.receipt("T1", "hermes", "verified")]
        result = summarize(self.manifest, rows, self.root)
        self.assertEqual(result["hermes_only"], 1)
        self.assertEqual(result["tied"], 1)
        self.assertEqual(result["paired_uplift"], .5)
        self.assertEqual(result["arms"]["single"]["cost_per_verified"], 2.5)
        self.assertEqual(result["arms"]["hermes"]["fault_verified_rate"], 1)
        self.assertFalse(result["positive_effect_evidence"])

    def test_complete_heldout_pair_supports_inference_not_replay(self):
        rows = [self.receipt(c, a, "verified" if a == "hermes" else "failed")
                for c in self.manifest["case_ids"] for a in ("single", "hermes")]
        result = summarize(self.manifest, rows, self.root)
        self.assertTrue(result["positive_effect_evidence"])
        self.assertEqual(result["paired_bootstrap_95_interval"], [1., 1.])
        self.manifest["held_out"] = False
        self.assertFalse(summarize(self.manifest, rows, self.root)["positive_effect_evidence"])
        self.manifest["held_out"] = True
        rows[1] = self.receipt("T0", "hermes", "verified", human_interventions=1)
        self.assertFalse(summarize(self.manifest, rows, self.root)["positive_effect_evidence"])

    def test_missing_cost_not_zero_and_blocked_kept(self):
        rows = [self.receipt("T0", "single", "blocked", cost_usd=None),
                self.receipt("T0", "hermes", "verified", cost_usd=None)]
        out = summarize(self.manifest, rows, self.root)
        self.assertEqual(out["arms"]["single"]["blocked"], 1)
        self.assertIsNone(out["arms"]["hermes"]["cost_per_verified"])
        self.assertFalse(out["eligible_for_comparative_inference"])

    def test_reject_duplicate_tampering_mismatched_budget_and_fake_success(self):
        valid = self.receipt("T0", "hermes", "verified")
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            summarize(self.manifest, [valid, valid], self.root)
        invalids = [
            valid | {"receipt_sha256": "0"*64},
            self.receipt("T1", "single", "verified", limits={"tokens": 999, "seconds":60}),
            self.receipt("T2", "single", "verified", tokens_used=1001),
            self.receipt("T3", "single", "verified", evidence={"commit_sha": "a"*40, "tests_run": 0}),
        ]
        for row in invalids:
            with self.assertRaises(ValueError):
                summarize(self.manifest, [row], self.root)
