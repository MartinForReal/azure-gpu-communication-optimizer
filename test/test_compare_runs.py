"""Exercise the offline replay through its subprocess CLI."""

import json
from pathlib import Path
import subprocess
import sys
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "compare-runs.py"


def run(elapsed_ms, attempts=None, *, fabric_escape=False, stale_match=False):
    return dict(elapsed_ms=elapsed_ms, attempts=["correct"] if attempts is None else attempts,
                fabric_escape=fabric_escape, stale_match=stale_match)


def replay(raw):
    return subprocess.run([sys.executable, "-B", str(SCRIPT)], input=raw,
                          text=True, capture_output=True, timeout=10)


class CompareRunsCLI(unittest.TestCase):
    def report(self, pairs, code):
        result = replay(json.dumps({"pairs": pairs}))
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    def test_one_fast_pair_is_only_diagnostic(self):
        report = self.report([{"a": run(100), "b": run(80)}], 1)
        self.assertEqual(report["status"], "diagnostic_only")
        self.assertEqual(report["pairs"], 1)
        self.assertEqual(report["a"]["median_ms"], 100)
        self.assertEqual(report["b"]["p95_ms"], 80)
        self.assertEqual(report["paired_median_delta_ms"], -20)
        self.assertIsNone(report["paired_ci95_ms"])
        self.assertIn("too_few_pairs", report["reasons"])

    def test_queue_outweighs_faster_execution(self):
        # A: 100 queue + 100 startup + 800 execution. B saves 300 in
        # execution but queues 400-429 longer than A.
        pairs = [{"a": run(1000), "b": run(1100 + i)} for i in range(30)]
        report = self.report(pairs, 1)
        self.assertEqual(report["status"], "diagnostic_only")
        self.assertEqual(report["b"]["median_ms"], 1114.5)
        self.assertEqual(report["b"]["p95_ms"], 1128)
        self.assertEqual(report["paired_median_delta_ms"], 114.5)
        self.assertEqual(report["paired_ci95_ms"], [109, 120])
        self.assertIn("median_gain_below_5_percent", report["reasons"])

    def test_pairing_changes_uncertainty_without_changing_arm_statistics(self):
        a = [100] * 15 + [200] * 15
        b = [80] * 15 + [160] * 15
        pairs = [{"a": run(x), "b": run(y)} for x, y in zip(a, b)]
        report = self.report(pairs, 0)
        self.assertEqual(report["kind"], "offline_coarse_screen")
        self.assertEqual(report["status"], "coarse_screen_pass")
        self.assertEqual(report["reasons"], [])
        self.assertEqual(report["paired_ci95_ms"], [-40, -20])

        shuffled = [{"a": run(x), "b": run(y)} for x, y in zip(a, reversed(b))]
        report2 = self.report(shuffled, 1)
        self.assertEqual((report2["a"], report2["b"]), (report["a"], report["b"]))
        self.assertEqual(report2["paired_ci95_ms"], [-120, 60])
        self.assertEqual(report2["reasons"], ["paired_interval_not_below_zero"])

    def test_tail_can_veto_at_the_proposal_threshold(self):
        for tail, code, reasons in [(105, 0, []), (106, 1, ["p95_regression_above_5_percent"])]:
            with self.subTest(p95=tail):
                pairs = [{"a": run(100), "b": run(y)} for y in [95] * 28 + [tail] * 2]
                report = self.report(pairs, code)
                self.assertEqual(report["b"]["median_ms"], 95)
                self.assertEqual(report["b"]["p95_ms"], tail)
                self.assertEqual(report["reasons"], reasons)

    def test_safety_veto_applies_to_both_arms_and_recovered_attempts(self):
        fixtures = [
            ("a", run(100, stale_match=True), "stale_matches", "stale_match"),
            ("b", run(80, fabric_escape=True), "fabric_escapes", "fabric_escape"),
            ("b", run(80, ["incorrect", "correct"]), None, "incorrect_result"),
        ]
        for arm, flagged, counter, reason in fixtures:
            with self.subTest(reason=reason):
                pairs = [{"a": run(100), "b": run(80)} for _ in range(30)]
                pairs[0][arm] = flagged
                report = self.report(pairs, 1)
                self.assertEqual(report["status"], "blocked_unsafe")
                self.assertIn(reason, report["reasons"])
                if counter:
                    self.assertEqual(report[arm][counter], 1)
                else:
                    self.assertEqual(report[arm]["attempt_outcomes"]["incorrect"], 1)

    def test_candidate_retry_failures_count_even_after_correct_results(self):
        pairs = [{"a": run(100), "b": run(80)} for _ in range(30)]
        pairs[0]["b"] = run(95, ["failed", "timeout", "correct"])
        report = self.report(pairs, 1)
        self.assertEqual(report["status"], "diagnostic_only")
        self.assertEqual(report["b"]["attempt_outcomes"],
                         {"correct": 30, "incorrect": 0, "failed": 1, "timeout": 1})
        self.assertEqual(report["b"]["p95_ms"], 80)
        self.assertIn("attempt_failure_regression", report["reasons"])

    def test_terminal_failures_withhold_unavailable_time_to_correct_result(self):
        pairs = [{"a": run(100), "b": run(80)} for _ in range(30)]
        pairs[0]["b"] = run(120, ["failed", "timeout"])
        pairs[1]["b"] = run(90, ["failed"])
        report = self.report(pairs, 1)
        self.assertEqual(report["pairs"], 30)
        self.assertEqual(report["a"]["median_ms"], 100)
        self.assertEqual(report["b"]["outcomes"],
                         {"correct": 28, "incorrect": 0, "failed": 1, "timeout": 1})
        self.assertIsNone(report["b"]["median_ms"])
        self.assertIsNone(report["b"]["p95_ms"])
        self.assertIsNone(report["paired_median_delta_ms"])
        self.assertIsNone(report["paired_ci95_ms"])
        self.assertIn("missing_correct_result", report["reasons"])

    def test_invalid_input_returns_fixed_error_without_echo(self):
        invalid_runs = [
            run(True), run(0), run(1.5), run(10**12 + 1), run(float("nan")),
            run(100, []), run(100, ["correct", "failed"]),
            run(100, ["RAW-MARKER"]), {**run(100), "fabric_escape": 0},
            {**run(100), "id": "RAW-MARKER"},
            {k: v for k, v in run(100).items() if k != "stale_match"},
        ]
        inputs = ['{"RAW-MARKER":', '{"pairs":[],"pairs":[]}', '{"pairs":[]}',
                  '[]', '{"pairs":[{"a":{}}]}', '[' * 2000]
        inputs += [json.dumps({"pairs": [{"a": run(100), "b": bad}]}) for bad in invalid_runs]
        for i, raw in enumerate(inputs):
            with self.subTest(case=i):
                result = replay(raw)
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stderr, "")
                self.assertEqual(json.loads(result.stdout), {"error": "invalid_input"})


if __name__ == "__main__":
    unittest.main()
