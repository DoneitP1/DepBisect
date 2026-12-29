import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Change, Outcome, SearchDeadline, isolate
from depbisect.summary import summarize


PASS, FAIL, UNKNOWN = Outcome.PASS, Outcome.FAIL, Outcome.UNKNOWN
A, B = Change("a", "1", "2"), Change("b", "1", "2")


class FinalConfirmation(unittest.TestCase):
    def test_rechecks_reduced_candidate_after_removals_without_reusing_cache(self):
        calls = []

        def probe(candidate):
            calls.append(candidate)
            return (FAIL if A in candidate else PASS), "test"

        result = isolate((A, B), probe, budget=6, confirm_final=2)
        self.assertEqual(calls, [(), (A, B), (B,), (A,), (A,), (A,)])
        self.assertEqual(result.changes, (A,))
        self.assertEqual(result.confirmation.status, "CONFIRMED")
        self.assertEqual([t.changes for t in result.confirmation.trials], [(A,), (A,)])
        self.assertEqual(len(result.trials), 4)
        self.assertEqual(result.status, "FOUND")

    def test_final_attempts_do_not_consume_the_removal_or_disjoint_search_allowance(self):
        def probe(candidate):
            return (FAIL if candidate else PASS), "test"

        result = isolate((A, B), probe, budget=5, confirm_final=2, find_disjoint=True)
        self.assertEqual(result.disjoint_search.stop_reason, "BUDGET_EXHAUSTED")
        self.assertEqual(len(result.trials), 3)
        self.assertEqual([t.changes for t in result.confirmation.trials], [(B,), (B,)])
        partial = isolate((A, B), probe, budget=4, confirm_final=2)
        self.assertEqual(partial.status, "PARTIAL")
        self.assertFalse(partial.one_minimal)
        self.assertEqual(partial.confirmation.status, "CONFIRMED")

    def test_pass_mixed_unknown_and_missing_candidate_are_not_confirmations(self):
        for fresh, status in [((PASS, PASS), "NOT_REPRODUCED"), ((FAIL, PASS), "INCONCLUSIVE"),
                              ((FAIL, UNKNOWN), "INCONCLUSIVE"), ((UNKNOWN, UNKNOWN), "INCONCLUSIVE")]:
            with self.subTest(fresh=fresh):
                outcomes = iter((PASS, FAIL, *fresh))
                result = isolate((A,), lambda c: (next(outcomes), "test"), budget=4, confirm_final=2)
                self.assertEqual(result.confirmation.status, status)
                self.assertEqual(tuple(t.outcome for t in result.confirmation.trials), fresh)
                self.assertEqual(result.trials[-1].outcome, FAIL)
        result = isolate((A,), lambda c: (PASS, "test"), confirm_final=2)
        self.assertEqual(result.confirmation.status, "NO_CANDIDATE")
        self.assertEqual(result.confirmation.trials, [])

    def test_shared_deadline_cannot_confirm_a_partial_group(self):
        now = [0]
        deadline = SearchDeadline(4, clock=lambda: now[0])

        def probe(candidate):
            now[0] += 1
            return (FAIL if candidate else PASS), "test"

        result = isolate((A,), probe, deadline=deadline, confirm_final=3)
        self.assertEqual(result.confirmation.status, "INCONCLUSIVE")
        self.assertEqual([t.outcome for t in result.confirmation.trials], [FAIL, UNKNOWN])
        self.assertEqual(result.confirmation.trials[-1].reason_code, "time_budget_exhausted")
        self.assertEqual(now[0], 4)

    def test_invalid_or_insufficient_allowance_is_rejected_before_execution(self):
        for n in (-1, True, 1.5, 1, 3):
            with self.subTest(n=n), self.assertRaisesRegex(ValueError, "confirm"):
                isolate((A,), lambda c: self.fail("unexpected probe"), budget=6, repeats=2, confirm_final=n)

    def test_cli_default_is_unchanged_and_bad_reservations_fail_before_setup(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good, bad = root / "good", root / "bad"
            good.write_text("a==1\n")
            bad.write_text("a==2\n")
            args = ["bisect", str(good), str(bad), "--project", directory, "--execute",
                    "--wheelhouse", directory, "--budget", "3"]
            output = io.StringIO()
            with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(output):
                runner.return_value.side_effect = [(PASS, "ok"), (FAIL, "test")]
                self.assertEqual(main([*args, "--json", "--test", "python"]), 0)
            report = json.loads(output.getvalue())
            self.assertNotIn("confirmation", report)
            self.assertNotIn("total_probes", report["summary"])
            self.assertEqual(runner.return_value.call_count, 2)
            with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as error:
                    main([*args, "--confirm-final", "2", "--test", "python"])
                self.assertEqual(error.exception.code, 2)
                runner.assert_not_called()

    def test_cli_keeps_repeat_groups_separate_and_withholds_unconfirmed_export(self):
        for final, code in ((FAIL, 0), (PASS, 2)):
            with self.subTest(final=final), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                good, bad, export = root / "good", root / "bad", root / "export"
                good.write_text("a==1\n")
                bad.write_text("a==2\n")
                output = io.StringIO()
                outcomes = iter((PASS, PASS, FAIL, FAIL, FAIL, final))
                with patch("depbisect.__main__.Runner", return_value=lambda c: (next(outcomes), "private")), \
                        contextlib.redirect_stdout(output):
                    actual = main(["bisect", str(good), str(bad), "--project", directory, "--execute",
                                   "--wheelhouse", directory, "--budget", "6", "--repeats", "2",
                                   "--confirm-final", "2", "--write-candidate", str(export),
                                   "--json", "--report-version", "1", "--test", "python"])
                self.assertEqual(actual, code)
                self.assertEqual(export.exists(), code == 0)
                report = json.loads(output.getvalue())["report"]
                self.assertEqual(report["summary"]["probes"], 4)
                self.assertEqual(report["summary"]["remaining_budget"], 0)
                self.assertEqual(len(report["repeated_candidates"]), 2)
                self.assertEqual(len(report["confirmation"]["trials"]), 2)
                saved = root / "report.json"
                saved.write_text(output.getvalue())
                summary = summarize(saved)
                self.assertIn("CONFIRMED" if code == 0 else "INCONCLUSIVE", summary)
                self.assertNotIn("private", summary)
                report["confirmation"]["trials"].pop()
                saved.write_text(json.dumps(report))
                with self.assertRaises(ValueError):
                    summarize(saved)
