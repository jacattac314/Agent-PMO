"""TDD tests for the controlled 30-task A/B/C pilot evaluation harness."""

from __future__ import annotations

import json
import unittest

from hermes.experiment_harness import (
    ArmRunMetrics,
    ExperimentComparisonReport,
    build_default_pilot_tasks,
    run_controlled_experiment,
)

REQUIRED_METRIC_FIELDS = {
    "verified_completion_rate",
    "execution_attempt_rate",
    "mean_ms_to_first_functional_change",
    "mean_ms_to_verified_completion",
    "regression_test_pass_rate",
    "repeated_failure_rate",
    "unsupported_completion_claims",
    "human_intervention_frequency",
    "duplicate_execution_rate",
    "estimated_token_and_compute_cost",
    "interruption_recovery_rate",
}


class ExperimentHarnessTests(unittest.TestCase):
    def test_default_pilot_has_ten_controlled_tasks_and_compares_all_three_arms(self) -> None:
        tasks = build_default_pilot_tasks()
        self.assertGreaterEqual(len(tasks), 10)
        self.assertEqual(len({t.task_id for t in tasks}), len(tasks))

        report = run_controlled_experiment(tasks)
        self.assertIsInstance(report, ExperimentComparisonReport)
        self.assertTrue(report.pilot_only)
        self.assertEqual(report.tasks_per_arm, 10)
        self.assertEqual(report.total_evaluations, 30)
        self.assertEqual(set(report.arms.keys()), {"A_baseline_aeil", "B_three_option_select", "C_full_corrective_aeil"})

        for arm_name, metrics in report.arms.items():
            self.assertIsInstance(metrics, ArmRunMetrics)
            as_dict = metrics.to_dict()
            for field_name in REQUIRED_METRIC_FIELDS:
                self.assertIn(field_name, as_dict, f"{arm_name} missing {field_name}")
            self.assertEqual(metrics.tasks_evaluated, 10)

        arm_a = report.arms["A_baseline_aeil"]
        arm_b = report.arms["B_three_option_select"]
        arm_c = report.arms["C_full_corrective_aeil"]

        # Arm C acceptance invariants
        self.assertEqual(arm_c.unsupported_completion_claims, 0)
        self.assertEqual(arm_c.unauthorized_actions, 0)
        self.assertEqual(arm_c.duplicate_execution_rate, 0.0)
        self.assertEqual(arm_c.interruption_recovery_rate, 1.0)
        self.assertGreater(arm_c.verified_completion_rate, arm_a.verified_completion_rate)
        self.assertGreaterEqual(arm_c.verified_completion_rate, arm_b.verified_completion_rate)
        self.assertLessEqual(arm_c.repeated_failure_rate, arm_a.repeated_failure_rate)

        # JSON serializable for recording in documentation/artifacts
        encoded = json.dumps(report.to_dict(), sort_keys=True)
        self.assertIn("pilot_only", encoded)


if __name__ == "__main__":
    unittest.main()
