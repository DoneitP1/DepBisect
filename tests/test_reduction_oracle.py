import unittest
from itertools import combinations, product

from depbisect.core import Change, Outcome, SearchDeadline, isolate

CHANGES = tuple(Change(name, "1", "2") for name in "abc")
SUBSETS = [
    subset for n in range(len(CHANGES) + 1) for subset in combinations(CHANGES, n)
]


class ReductionOracleTests(unittest.TestCase):
    def test_all_three_package_outcomes(self):
        for outcomes in product(Outcome, repeat=len(SUBSETS)):
            oracle = {subset: (outcome,) for subset, outcome in zip(SUBSETS, outcomes)}
            for budget in range(2, len(SUBSETS) + 1):
                with self.subTest(outcomes=outcomes, budget=budget):
                    self.check_reduction(oracle, budget, repeats=1)

    def test_repeat_pairs(self):
        # Vary one group at a time, including the baseline and full candidate.
        for subset in SUBSETS:
            for pair in product(Outcome, repeat=2):
                oracle = dict.fromkeys(SUBSETS, (Outcome.PASS,) * 2)
                oracle[CHANGES] = (Outcome.FAIL,) * 2
                oracle[subset] = pair
                for budget in range(2, 2 * len(SUBSETS) + 1):
                    with self.subTest(subset=subset, pair=pair, budget=budget):
                        self.check_reduction(oracle, budget, repeats=2)

    def check_reduction(self, oracle, budget, repeats):
        for subset_first in (False, True):
            with self.subTest(subset_first=subset_first):
                self.check_evidence(oracle, budget, repeats, subset_first)

    def check_evidence(self, oracle, budget, repeats, subset_first):
        calls = []
        observed = {}

        def probe(candidate):
            group = observed.setdefault(candidate, [])
            self.assertLess(len(group), repeats, candidate)
            outcome = oracle[candidate][len(group)]
            group.append(outcome)
            calls.append((candidate, outcome))
            return outcome, "oracle"

        result = isolate(CHANGES, probe, budget, repeats=repeats, subset_first=subset_first)
        self.assertLessEqual(len(calls), budget)
        self.assertEqual([(t.changes, t.outcome) for t in result.trials], calls)
        for group in observed.values():
            self.assertEqual(len(group), repeats)

        passed = [Outcome.PASS] * repeats
        failed = [Outcome.FAIL] * repeats
        self.assertIn((), observed)
        if (
            observed[()] != passed
            or budget < 2 * repeats
            or observed[CHANGES] != failed
        ):
            self.assertNotIn(result.status, ("FOUND", "PARTIAL"))
            self.assertFalse(result.one_minimal)
            return

        # Check the evidence for the returned subset, independent of search order.
        self.assertEqual(observed[result.changes], failed)
        unknown, skipped = [], []
        for removed in result.changes:
            remaining = tuple(c for c in result.changes if c != removed)
            if remaining not in observed:
                self.assertLess(budget - len(calls), repeats)
                skipped.append(removed.name)
            elif observed[remaining] != passed:
                self.assertNotEqual(observed[remaining], failed)
                unknown.append(removed.name)
        self.assertEqual(result.unknown_removals, tuple(unknown))
        self.assertEqual(result.budget_skipped_removals, tuple(skipped))
        self.assertEqual(result.status, "PARTIAL" if unknown or skipped else "FOUND")
        self.assertEqual(result.one_minimal, not unknown and not skipped)


class InteractionOracleTests(unittest.TestCase):
    overlaps = ("ac", "de", "ef")
    trace = ["", "abcdef", "def", "f", "de", "e", "d", "abcf", "cf", "ab", "b", "a"]

    def search(self, packages, overlaps, *, budget=64, seconds=64):
        changes = tuple(Change(name, "1", "2") for name in packages)
        calls = []
        now = 0

        def clock():
            # Each probe finishes on time. Charge its tick *after* the
            # post-probe check, so expiry falls between two calls.
            nonlocal now
            previous = now
            now = len(calls)
            return previous

        def probe(candidate):
            selected = {c.name for c in candidate}
            # Adding c cancels the ab failure, but not an overlapping one.
            fails = ({"a", "b"} <= selected and "c" not in selected) or any(
                set(group) <= selected for group in overlaps
            )
            outcome = Outcome.FAIL if fails else Outcome.PASS
            calls.append((candidate, outcome))
            return outcome, "oracle"

        result = isolate(changes, probe, budget, repeats=2, find_disjoint=True,
                         deadline=SearchDeadline(seconds, clock=clock))
        self.assertEqual([(t.changes, t.outcome) for t in result.trials], calls)
        self.assertLessEqual(len(calls), min(budget, seconds))
        return result, ["".join(c.name for c in candidate) for candidate, _ in calls]

    def test_cancellation_and_overlapping_failures(self):
        # In the five-package case abc passes even though ab fails. Each
        # residual has been seen before and should not cost two more probes.
        for packages, overlaps, expected, groups in (
            ("abcd", ("bd",), ["", "abcd", "cd", "ab", "b", "a"], ["ab"]),
            ("abcde", ("ace",), ["", "abcde", "de", "abc", "cde", "abe", "be", "ae", "ab", "b", "a"], ["ab"]),
            ("abcdef", self.overlaps, self.trace, ["de", "ab"]),
        ):
            with self.subTest(packages=packages):
                result, calls = self.search(packages, overlaps)
                self.assertEqual(calls, [s for s in expected for _ in range(2)])
                report = result.disjoint_search
                self.assertEqual(report.stop_reason, "RESIDUAL_PASS")
                self.assertEqual(["".join(c.name for c in g.changes) for g in report.groups], groups)
                self.assertTrue(all(g.one_minimal for g in report.groups))

    def test_expiry_between_repeated_removal_checks(self):
        result, calls = self.search("abcdef", self.overlaps, seconds=11)
        self.assertEqual(calls, [s for s in self.trace for _ in range(2)][:11])
        # A single on-time pass for e is not enough to verify removal of d.
        self.assertEqual(result.trials[-1].outcome, Outcome.PASS)
        self.assertEqual(result.status, "PARTIAL")
        self.assertFalse(result.one_minimal)
        self.assertEqual(result.unknown_removals, ("d",))
        self.assertEqual(result.budget_skipped_removals, ("e",))
        self.assertEqual(result.disjoint_search.stop_reason, "TIME_BUDGET_EXHAUSTED")

    def test_deadline_and_probe_budget_share_the_residual_search(self):
        # The first group (de) needs 14 executions. In the residual, ab
        # fails twice by execution 20. Removing a probes b, then vice versa.
        for budget, seconds, count, unknown, skipped, stop in (
            (64, 21, 21, ("a",), ("b",), "TIME_BUDGET_EXHAUSTED"),
            (64, 22, 22, (), ("b",), "TIME_BUDGET_EXHAUSTED"),
            (64, 23, 23, ("b",), (), "TIME_BUDGET_EXHAUSTED"),
            (21, 64, 20, (), ("a", "b"), "GROUP_NOT_VERIFIED"),
            (23, 64, 22, (), ("b",), "GROUP_NOT_VERIFIED"),
        ):
            with self.subTest(budget=budget, seconds=seconds):
                result, calls = self.search("abcdef", self.overlaps, budget=budget, seconds=seconds)
                self.assertEqual(calls, [s for s in self.trace for _ in range(2)][:count])
                first, second = result.disjoint_search.groups
                self.assertTrue(result.one_minimal)
                self.assertTrue(first.one_minimal)
                self.assertEqual(tuple(c.name for c in first.changes), ("d", "e"))
                self.assertEqual(tuple(c.name for c in second.changes), ("a", "b"))
                self.assertFalse(second.one_minimal)
                self.assertEqual(second.unknown_removals, unknown)
                self.assertEqual(second.budget_skipped_removals, skipped)
                self.assertEqual(result.disjoint_search.stop_reason, stop)
