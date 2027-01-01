"""Minimum cardinality is a stronger claim than passing every single removal."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Change, Outcome, SearchDeadline, isolate


CHANGES = tuple(Change(name, "1", "2") for name in "abcd")


def names(changes):
    return "".join(change.name for change in changes)


def local_trap(changes):
    selected = names(changes)
    return (Outcome.FAIL if "a" in selected or "cd" in selected else Outcome.PASS), "test"


class MinimumSearchTests(unittest.TestCase):
    def test_smaller_failure_outside_the_local_minimum(self):
        local = isolate(CHANGES, local_trap)
        self.assertTrue(local.one_minimal)
        self.assertEqual(names(local.changes), "cd")

        result = isolate(CHANGES, local_trap, find_minimum=True)
        self.assertEqual(names(result.changes), "a")
        self.assertTrue(result.minimum_search.verified)
        self.assertEqual(result.status, "FOUND")
        self.assertEqual([names(t.changes) for t in result.trials], ["", "abcd", "a"])

    def test_ties_follow_input_order_and_removals_reuse_complete_repeats(self):
        def probe(changes):
            fail = names(changes) in ("dcba", "db", "ca")
            return (Outcome.FAIL if fail else Outcome.PASS), "test"

        result = isolate(CHANGES[::-1], probe, repeats=2, find_minimum=True)
        self.assertEqual(names(result.changes), "db")
        self.assertTrue(result.minimum_search.verified)
        self.assertEqual([names(t.changes) for t in result.trials],
                         [s for s in ("", "dcba", "d", "c", "b", "a", "dc", "db") for _ in range(2)])

    def test_unknown_outside_removals_blocks_only_the_stronger_claim(self):
        def probe(changes):
            if names(changes) == "a":
                return Outcome.UNKNOWN, "inconclusive"
            return (Outcome.FAIL if "bc" in names(changes) else Outcome.PASS), "test"

        result = isolate(CHANGES, probe, find_minimum=True)
        self.assertEqual(names(result.changes), "bc")
        self.assertTrue(result.one_minimal)
        self.assertFalse(result.minimum_search.verified)
        self.assertEqual(result.minimum_search.stop_reason, "UNKNOWN")

    def test_mixed_repeats_and_unattempted_removals_stay_distinct(self):
        outcomes = iter([Outcome.PASS, Outcome.PASS, Outcome.FAIL, Outcome.FAIL,
                         Outcome.PASS, Outcome.FAIL])
        result = isolate(CHANGES[:2], lambda changes: (next(outcomes), "test"),
                         repeats=2, budget=7, find_minimum=True)
        self.assertEqual(len(result.trials), 6)
        self.assertEqual(result.status, "PARTIAL")
        self.assertEqual(result.unknown_removals, ("b",))
        self.assertEqual(result.budget_skipped_removals, ("a",))
        self.assertFalse(result.minimum_search.verified)
        self.assertEqual(result.minimum_search.stop_reason, "BUDGET_EXHAUSTED")

    def test_full_failure_needs_all_smaller_subsets(self):
        def probe(changes):
            return (Outcome.FAIL if changes == CHANGES else Outcome.PASS), "test"

        for budget in (15, 16):
            with self.subTest(budget=budget):
                result = isolate(CHANGES, probe, budget=budget, find_minimum=True)
                self.assertEqual(result.changes, CHANGES)
                self.assertEqual(len({trial.changes for trial in result.trials}), budget)
                self.assertEqual(result.minimum_search.verified, budget == 16)

    def test_deadline_during_a_repeat_does_not_establish_evidence(self):
        now = [0]
        deadline = SearchDeadline(4.5, clock=lambda: now[0])

        def probe(changes):
            now[0] += 1
            return local_trap(changes)

        result = isolate(CHANGES, probe, deadline=deadline, repeats=2, find_minimum=True)
        self.assertEqual(len(result.trials), 5)
        self.assertEqual(result.trials[-1].outcome, Outcome.UNKNOWN)
        self.assertEqual(result.changes, CHANGES)
        self.assertFalse(result.minimum_search.verified)
        self.assertEqual(result.minimum_search.stop_reason, "TIME_BUDGET_EXHAUSTED")

    def test_requires_a_passing_baseline_and_a_reproduced_failure(self):
        for observed, status in ((Outcome.PASS, "REGRESSION_NOT_REPRODUCED"),
                                 (Outcome.FAIL, "BASELINE_NOT_PASSING")):
            with self.subTest(observed=observed):
                result = isolate(CHANGES, lambda changes: (observed, "test"), find_minimum=True)
                self.assertEqual(result.status, status)
                self.assertFalse(result.minimum_search.verified)
                self.assertLessEqual(len(result.trials), 2)

    def test_rejects_unbounded_or_conflicting_searches_before_probing(self):
        many = tuple(Change(f"p{i}", "1", "2") for i in range(13))
        with self.assertRaisesRegex(ValueError, "12"):
            isolate(many, self.fail, find_minimum=True)
        with self.assertRaisesRegex(ValueError, "find_disjoint"):
            isolate(CHANGES, self.fail, find_minimum=True, find_disjoint=True)

    def test_cli_rejects_a_large_selection_before_setting_up_the_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            good, bad = (Path(directory) / name for name in ("good.txt", "bad.txt"))
            good.write_text("")
            bad.write_text("".join(f"p{i}==1\n" for i in range(13)))
            out = io.StringIO()
            with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(out), \
                 self.assertRaises(SystemExit) as error:
                main(["bisect", str(good), str(bad), "--project", directory,
                      "--wheelhouse", directory, "--execute", "--json-errors",
                      "--find-minimum", "--test", "python"])
            self.assertEqual(error.exception.code, 2)
            self.assertIn("--include", json.loads(out.getvalue())["error"]["message"])
            runner.assert_not_called()

    def test_cli_opt_in_and_scope(self):
        with tempfile.TemporaryDirectory() as directory:
            good, bad = (Path(directory) / name for name in ("good.txt", "bad.txt"))
            good.write_text("".join(f"{c.name}==1\n" for c in CHANGES))
            bad.write_text("".join(f"{c.name}==2\n" for c in CHANGES))

            def run(*options):
                out = io.StringIO()
                with patch("depbisect.__main__.Runner", return_value=local_trap), \
                     contextlib.redirect_stdout(out):
                    code = main(["bisect", str(good), str(bad), "--project", directory,
                                 "--wheelhouse", directory, "--execute", *options, "--test", "python"])
                self.assertEqual(code, 0)
                return out.getvalue()

            self.assertNotIn("minimum_search", json.loads(run("--json")))
            scoped = json.loads(run("--json", "--find-minimum", "--include", "c", "--include", "d"))
            self.assertEqual([c["name"] for c in scoped["changes"]], ["c", "d"])
            self.assertTrue(scoped["minimum_search"]["verified"])
            self.assertIn("Verified minimum cardinality: True", run("--find-minimum"))
