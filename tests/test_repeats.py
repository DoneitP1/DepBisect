import contextlib
from collections import Counter
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect.core import Change, Outcome, isolate
from depbisect.__main__ import main
from depbisect.runner import ProbeResult


class RepeatedProbes(unittest.TestCase):
    changes = (Change('a', '1', '2'), Change('b', '1', '2'))

    def test_alternating_failure_is_not_verified(self):
        calls = Counter()
        def oracle(changes):
            calls[changes] += 1
            return (Outcome.FAIL if changes and calls[changes] % 2 else Outcome.PASS), 'test'
        result = isolate(self.changes, oracle, repeats=2)
        self.assertEqual(result.status, 'REGRESSION_NOT_REPRODUCED')
        self.assertFalse(result.one_minimal)
        self.assertEqual([t.outcome for t in result.trials], [Outcome.PASS, Outcome.PASS, Outcome.FAIL, Outcome.PASS])

    def test_trial_phase_timings_snapshot_reused_mapping(self):
        timings = {}
        expected = []

        def oracle(changes):
            timings.clear()
            timings["test"] = len(expected) + 0.25
            expected.append(dict(timings))
            outcome = Outcome.FAIL if len(changes) == 2 else Outcome.PASS
            return ProbeResult(outcome, "test", "test", "test_result", timings)

        result = isolate(self.changes, oracle, repeats=2)
        self.assertGreater(len(result.trials), 2)
        self.assertEqual([trial.phase_seconds for trial in result.trials], expected)
        timings.clear()
        timings["setup"] = 99.0
        self.assertEqual([trial.phase_seconds for trial in result.trials], expected)

    def test_stable_interaction_and_group_cache(self):
        calls = Counter()
        def oracle(changes):
            calls[changes] += 1
            return (Outcome.FAIL if len(changes) == 2 else Outcome.PASS), 'test'
        result = isolate(self.changes, oracle, repeats=3)
        self.assertEqual(result.status, 'FOUND')
        self.assertEqual(result.changes, self.changes)
        self.assertEqual(len(result.trials), 12)
        self.assertTrue(all(n == 3 for n in calls.values()))

    def test_unknown_repeat_prevents_minimality(self):
        calls = Counter()
        def oracle(changes):
            calls[changes] += 1
            if len(changes) == 2:
                return Outcome.FAIL, 'regression'
            if changes and calls[changes] == 2:
                return Outcome.UNKNOWN, 'timeout'
            return Outcome.PASS, 'baseline'
        result = isolate(self.changes, oracle, repeats=2)
        self.assertEqual(result.status, 'PARTIAL')
        self.assertEqual(set(result.unknown_removals), {'a', 'b'})
        self.assertEqual(result.budget_skipped_removals, ())

    def test_budget_never_starts_incomplete_group(self):
        for budget in range(2, 13):
            with self.subTest(budget=budget):
                result = isolate(self.changes, lambda c: (Outcome.FAIL if len(c) == 2 else Outcome.PASS, 'test'), budget, repeats=3)
                self.assertLessEqual(len(result.trials), budget)
                self.assertEqual(len(result.trials) % 3, 0)
                if 6 <= budget < 12:
                    self.assertEqual(result.status, 'PARTIAL')
                    self.assertTrue(result.budget_skipped_removals)
                if budget < 12:
                    self.assertFalse(result.one_minimal)

    def test_validation(self):
        for invalid in (0, -1, 1.5, True):
            with self.assertRaisesRegex(ValueError, 'repeats'):
                isolate(self.changes, lambda c: (Outcome.PASS, 'test'), repeats=invalid)

    def test_cli_reports_real_attempts_aggregates_and_no_flaky_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good, bad, target = root / 'good.txt', root / 'bad.txt', root / 'candidate.txt'
            good.write_text('a==1\n')
            bad.write_text('a==2\n')
            output, error = io.StringIO(), io.StringIO()
            calls = Counter()
            def oracle(changes):
                calls[changes] += 1
                return (Outcome.FAIL if changes and calls[changes] % 2 else Outcome.PASS), 'test'
            with patch('depbisect.__main__.Runner', return_value=oracle), contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
                code = main(['bisect', str(good), str(bad), '--project', directory,
                             '--wheelhouse', directory, '--execute', '--json', '--progress',
                             '--budget', '5', '--repeats', '2', '--write-candidate', str(target), '--test', 'python'])
            self.assertEqual(code, 2)
            self.assertFalse(target.exists())
            report = json.loads(output.getvalue())
            self.assertEqual(report['summary']['probes'], 4)
            self.assertEqual(report['summary']['remaining_budget'], 1)
            self.assertEqual(report['candidate_export']['status'], 'NOT_WRITTEN')
            self.assertEqual([g['outcome'] for g in report['repeated_candidates']], ['PASS', 'UNKNOWN'])
            self.assertEqual([g['trial_indices'] for g in report['repeated_candidates']], [[0, 1], [2, 3]])
            self.assertEqual(len(error.getvalue().splitlines()), 8)

    def _repeat_report(self, outcomes, budget):
        # Separate probes by gaps that must not count towards a candidate's time.
        ticks = [
            t for i in range(len(outcomes)) for t in (10 * i, 10 * i + (i + 1) / 4)
        ]
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as directory:
            good, bad = Path(directory) / "good.txt", Path(directory) / "bad.txt"
            good.write_text("a==1\nb==1\n")
            bad.write_text("a==2\nb==2\n")
            with (
                patch("depbisect.core.monotonic", side_effect=ticks),
                patch("depbisect.__main__.Runner") as runner,
                contextlib.redirect_stdout(output),
            ):
                runner.return_value.side_effect = [(o, "test") for o in outcomes]
                args = ["bisect", str(good), str(bad), "--project", directory]
                args += ["--wheelhouse", directory, "--execute", "--json"]
                args += ["--repeats", "3", "--budget", str(budget), "--test", "python"]
                main(args)
        return json.loads(output.getvalue())

    def test_cli_explains_repeated_outcomes(self):
        passed, failed, unknown = Outcome.PASS, Outcome.FAIL, Outcome.UNKNOWN
        outcomes = [passed] * 3 + [failed] * 3
        outcomes += [passed, failed, passed]
        outcomes += [passed, failed, unknown]
        report = self._repeat_report(outcomes, budget=12)
        groups = report["repeated_candidates"]
        expected = [
            ("PASS", "UNANIMOUS", {"PASS": 3, "FAIL": 0, "UNKNOWN": 0}, 1.5),
            ("FAIL", "UNANIMOUS", {"PASS": 0, "FAIL": 3, "UNKNOWN": 0}, 3.75),
            ("UNKNOWN", "MIXED_OUTCOMES", {"PASS": 2, "FAIL": 1, "UNKNOWN": 0}, 6),
            ("UNKNOWN", "UNKNOWN_ATTEMPT", {"PASS": 1, "FAIL": 1, "UNKNOWN": 1}, 8.25),
        ]
        for group, evidence in zip(groups, expected, strict=True):
            outcome, reason, counts, seconds = evidence
            self.assertEqual(group["outcome"], outcome)
            self.assertEqual(group["reason"], reason)
            self.assertEqual(group["attempts"], 3)
            self.assertEqual(group["outcomes"], counts)
            self.assertEqual(group["total_probe_seconds"], seconds)

    def test_cli_distinguishes_skipped_groups_from_unknown_attempts(self):
        self.assertEqual(self._repeat_report([], budget=2)["repeated_candidates"], [])
        observed = self._repeat_report([Outcome.UNKNOWN] * 3, budget=3)
        (group,) = observed["repeated_candidates"]
        self.assertEqual(group["reason"], "UNKNOWN_ATTEMPT")
        self.assertEqual(group["outcomes"]["UNKNOWN"], 3)

        report = self._repeat_report([Outcome.PASS] * 3 + [Outcome.FAIL] * 3, budget=8)
        self.assertEqual(report["budget_skipped_removals"], ["a", "b"])
        self.assertEqual(len(report["repeated_candidates"]), 2)
        self.assertEqual(report["summary"]["remaining_budget"], 2)
