import contextlib
import io
import json
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Change, Outcome, SearchDeadline, isolate
from depbisect.runner import Runner
from depbisect.summary import summarize


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class TimeBudgetTests(unittest.TestCase):
    changes = (Change("a", "1", "2"), Change("b", "1", "2"))

    def search(self, limit, repeats=1, delay=1):
        clock = Clock()
        deadline = SearchDeadline(limit, clock=clock)
        calls = []

        def oracle(changes):
            calls.append(changes)
            clock.advance(delay)
            return (Outcome.FAIL if changes == self.changes else Outcome.PASS), "test"

        result = isolate(self.changes, oracle, repeats=repeats, deadline=deadline)
        return result, calls, deadline

    def test_reject_invalid_budget(self):
        for invalid in (0, -1, float("inf"), float("nan"), True, "2"):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "time budget"):
                SearchDeadline(invalid)

    def test_expired_before_first_probe(self):
        clock = Clock()
        deadline = SearchDeadline(2, clock=clock)
        clock.advance(2)
        result = isolate(self.changes, lambda c: self.fail("probe started"), deadline=deadline)
        self.assertEqual(result.status, "BASELINE_NOT_PASSING")
        self.assertEqual(result.boundary_evidence, "NOT_ATTEMPTED")
        self.assertEqual(result.trials, [])
        self.assertFalse(result.one_minimal)

    def test_late_baseline_never_passes(self):
        report, calls, deadline = self.search(1)
        self.assertEqual(calls, [()])
        self.assertEqual(report.boundary_evidence, "OBSERVED_UNKNOWN")
        self.assertEqual(report.trials[0].outcome, Outcome.UNKNOWN)
        self.assertEqual(report.trials[0].reason_code, "time_budget_exhausted")

    def test_late_failure_never_establishes_regression(self):
        report, calls, _ = self.search(1.5)
        self.assertEqual(calls, [(), self.changes])
        self.assertEqual(report.status, "REGRESSION_NOT_REPRODUCED")
        self.assertEqual(report.boundary_evidence, "OBSERVED_UNKNOWN")
        self.assertFalse(report.one_minimal)

    def test_skipped_removal_never_verifies_minimality(self):
        report, calls, _ = self.search(2.5)
        self.assertEqual(report.status, "PARTIAL")
        self.assertFalse(report.one_minimal)
        self.assertEqual(report.changes, self.changes)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(report.unknown_removals), 1)
        self.assertEqual(len(report.budget_skipped_removals), 1)

    def test_incomplete_repeat_group_and_existing_probe_limit(self):
        report, calls, _ = self.search(2.5, repeats=2)
        self.assertEqual(len(calls), 3)
        self.assertEqual(report.status, "REGRESSION_NOT_REPRODUCED")
        self.assertEqual(report.boundary_evidence, "OBSERVED_UNKNOWN")
        self.assertFalse(report.one_minimal)
        deadline = SearchDeadline(100, clock=Clock())
        report = isolate(self.changes, lambda c: self.fail("started incomplete group"),
                         budget=2, repeats=3, deadline=deadline)
        self.assertEqual(report.trials, [])

    def test_complete_search_not_changed(self):
        result, calls, deadline = self.search(20, repeats=2)
        self.assertTrue(result.one_minimal)
        self.assertEqual(result.status, "FOUND")
        self.assertEqual(len(calls), 8)
        self.assertEqual(deadline.remaining(), 12)

    def test_default_python_setup_obeys_per_phase_timeout(self):
        for budget, expected_timeout, reason, reason_code in (
            (None, 3, "environment setup timed out", "timeout"),
            (10, 3, "environment setup timed out", "timeout"),
            (1, 1, "search time budget exhausted", "time_budget_exhausted"),
        ):
            with self.subTest(budget=budget), tempfile.TemporaryDirectory() as directory:
                deadline = SearchDeadline(budget, clock=Clock()) if budget is not None else None
                runner = Runner({}, Path(directory), None, ["python"], 3, deadline=deadline)
                with patch("venv.EnvBuilder.create"), patch(
                    "depbisect.runner.subprocess.run",
                    side_effect=subprocess.TimeoutExpired([], expected_timeout),
                ) as run:
                    result = runner(())
                run.assert_called_once()
                flag = "--copies" if os.name == "nt" else "--symlinks"
                self.assertEqual(run.call_args.args[0][:-1], [sys.executable, "-I", "-m", "venv", flag])
                self.assertEqual(run.call_args.kwargs["timeout"], expected_timeout)
                self.assertEqual(result, (Outcome.UNKNOWN, reason))
                self.assertEqual((result.phase, result.reason_code), ("setup", reason_code))

    def test_runner_caps_timeout_and_stops_before_next_phase(self):
        clock = Clock()
        deadline = SearchDeadline(10, clock=clock)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            runner = Runner({"a": "1"}, root, None, ["python"], 8, deadline=deadline)
            timeouts = []

            def run(args, *, timeout, **kwargs):
                timeouts.append(timeout)
                if len(timeouts) == 1:
                    clock.advance(4)
                    return subprocess.CompletedProcess(args, 0)
                raise subprocess.TimeoutExpired(args, timeout)

            with patch("depbisect.runner.subprocess.run", side_effect=run):
                result = runner(())
            self.assertEqual(timeouts, [8, 6])
            self.assertEqual(result[0], Outcome.UNKNOWN)
            self.assertEqual(result.reason_code, "time_budget_exhausted")
            self.assertEqual(result.phase, "install")

    def test_runner_per_phase_timeout_keeps_original_reason(self):
        clock = Clock()
        deadline = SearchDeadline(10, clock=clock)
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner({"a": "1"}, Path(directory), None, ["python"], 2,
                            deadline=deadline)
            with patch("depbisect.runner.subprocess.run", side_effect=[
                subprocess.CompletedProcess([], 0), subprocess.TimeoutExpired([], 2),
            ]):
                result = runner(())
            self.assertEqual(result.reason_code, "timeout")

    def test_selected_python_uses_its_own_executable_and_both_limits(self):
        clock = Clock()
        deadline = SearchDeadline(5, clock=clock)
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner({"a": "1"}, Path(directory), None, ["python"], 3,
                            python=Path(directory) / "chosen-python", deadline=deadline)
            with patch("depbisect.runner.subprocess.run", side_effect=[
                    subprocess.CompletedProcess([], 0), subprocess.TimeoutExpired([], 3),
            ]) as run:
                result = runner(())
            self.assertEqual(run.call_args_list[0].args[0][0], str(runner.python))
            self.assertEqual(run.call_args_list[0].kwargs["timeout"], 3)
            self.assertEqual(result.reason_code, "timeout")
            self.assertEqual(result.phase, "install")

        clock = Clock()
        deadline = SearchDeadline(1, clock=clock)
        with tempfile.TemporaryDirectory() as directory:
            runner = Runner({}, Path(directory), None, ["python"], 3,
                            python=Path(directory) / "chosen-python", deadline=deadline)
            with patch("depbisect.runner.subprocess.run",
                       side_effect=subprocess.TimeoutExpired([], 1)) as run:
                result = runner(())
            self.assertEqual(run.call_args.args[0][0], str(runner.python))
            self.assertEqual(run.call_args.kwargs["timeout"], 1)
            self.assertEqual(result.phase, "setup")
            self.assertEqual(result.reason_code, "time_budget_exhausted")
            self.assertEqual(result[0], Outcome.UNKNOWN)

    def test_cli_partial_repeat_report_round_trips(self):
        clock = Clock()
        deadline = SearchDeadline(2.5, clock=clock)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good, bad, report_path, export = [root / n for n in ("good.txt", "bad.txt", "report.json", "candidate.txt")]
            good.write_text("a==1\n")
            bad.write_text("a==2\n")
            output = io.StringIO()

            def oracle(changes):
                clock.advance(1)
                return (Outcome.FAIL if changes else Outcome.PASS), "test"

            with patch("depbisect.__main__.SearchDeadline", return_value=deadline), \
                 patch("depbisect.__main__.Runner", return_value=oracle), contextlib.redirect_stdout(output):
                code = main(["bisect", str(good), str(bad), "--project", directory,
                             "--wheelhouse", directory, "--execute", "--time-budget", "2.5",
                             "--repeats", "2", "--json", "--write-candidate", str(export), "--test", "python"])
            report = json.loads(output.getvalue())
            self.assertEqual(code, 2)
            self.assertFalse(export.exists())
            self.assertEqual(report["summary"]["probes"], 3)
            self.assertTrue(report["summary"]["time_budget_exhausted"])
            self.assertEqual(report["repeated_candidates"][-1]["outcome"], "UNKNOWN")
            self.assertEqual(report["repeated_candidates"][-1]["reason"], "TIME_BUDGET_EXHAUSTED")
            report_path.write_text(output.getvalue())
            self.assertIn("time budget exhausted", summarize(report_path))
