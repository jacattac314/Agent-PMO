"""Certification scorer rejects fake, skipped, and incomplete execution records."""
import unittest
from pathlib import Path
from unittest.mock import patch

from acceptance.certification import CASES, certify, graded_result, run_round, validate_inputs


class CertificationTests(unittest.TestCase):
    def test_exact_results_only(self):
        good = {"exit_code": 0, "passed": True, "tests_run": len(CASES),
                "sandbox_backend": "srt", "output": f"Ran {len(CASES)} tests\n\nOK"}
        self.assertTrue(graded_result(good))
        for patch_ in ({"tests_run": 0}, {"sandbox_backend": "none"}, {"sandbox_backend": "inherited"}, {"exit_code": 1},
                       {"output": f"Ran {len(CASES)} tests\nOK (skipped=1)"},
                       {"passed": False}, {"output": "Agent says success"}):
            with self.subTest(patch=patch_):
                self.assertFalse(graded_result(good | patch_))

    def test_reject_abbreviated_commit_and_fixture_mutation(self):
        with self.assertRaises(ValueError):
            validate_inputs(Path("."), "a" * 7, "b" * 40)
        with patch("acceptance.certification.git_out", side_effect=["a"*40, "b"*40, "c"*40, "d"*40]):
            with self.assertRaisesRegex(ValueError, "fixture changed"):
                validate_inputs(Path("."), "a"*40, "b"*40)

    def test_missing_sandbox_cannot_be_certified(self):
        with patch("acceptance.certification.validate_inputs", return_value={}), \
             patch("acceptance.certification.probe_execution_sandbox", return_value={"ready": False}), \
             patch("acceptance.certification.fresh_checkout") as checkout:
            r = run_round(Path("."), "a"*40, "b"*40, 1)
            self.assertEqual(r["status"], "blocked_environment")
            self.assertFalse(r["passed"])
            checkout.assert_not_called()

    def test_inherited_marker_does_not_certify_top_level_evaluator(self):
        with patch("acceptance.certification.validate_inputs", return_value={}), \
             patch("acceptance.certification.probe_execution_sandbox",
                   return_value={"ready": True, "backend": "inherited"}), \
             patch("acceptance.certification.fresh_checkout") as checkout:
            result = run_round(Path("."), "a"*40, "b"*40, 1)
            self.assertFalse(result["passed"])
            checkout.assert_not_called()

    def test_three_rounds_and_no_live_claim(self):
        with patch("acceptance.certification.run_round", side_effect=[
            {"passed": True}, {"passed": True}, {"passed": False}]):
            self.assertFalse(certify(Path("."), "a"*40, "b"*40)["certified_controlled"])
        with patch("acceptance.certification.run_round", return_value={"passed": True}) as run:
            report = certify(Path("."), "a"*40, "b"*40)
            self.assertEqual(run.call_count, 3)
            self.assertTrue(report["certified_controlled"])
            self.assertFalse(report["live_certified"])
            self.assertEqual(report["live_agent_runs"], 0)
