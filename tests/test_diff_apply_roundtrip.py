import random
import unittest

from depbisect.core import apply, diff

NAMES = ("alpha", "beta", "gamma", "delta", "epsilon", "zeta")
VERSIONS = ("1.0", "1.1", "2.0", "2.0rc1")


def generated_pairs(count=200, seed=20261229):
    rng = random.Random(seed)
    for _ in range(count):
        good = {}
        bad = {}
        for name in NAMES:
            if rng.random() < 0.75:
                good[name] = rng.choice(VERSIONS)
            if rng.random() < 0.75:
                bad[name] = rng.choice(VERSIONS)
        yield good, bad


class DiffApplyRoundTrip(unittest.TestCase):
    def test_generated_pairs_round_trip_both_ways(self):
        saw_add = saw_remove = saw_update = False
        for good, bad in generated_pairs():
            good_before = dict(good)
            bad_before = dict(bad)
            changes = diff(good, bad)
            saw_add |= any(c.before is None for c in changes)
            saw_remove |= any(c.after is None for c in changes)
            saw_update |= any(
                c.before is not None and c.after is not None for c in changes
            )
            self.assertEqual(apply(good, changes), bad)
            self.assertEqual(apply(bad, diff(bad, good)), good)
            # Neither input is mutated by diff or apply.
            self.assertEqual(good, good_before)
            self.assertEqual(bad, bad_before)
        # The generated set really exercises all three change kinds.
        self.assertTrue(saw_add and saw_remove and saw_update)

    def test_canonical_ordering_across_insertion_orders(self):
        for good, bad in generated_pairs(count=50, seed=7):
            reversed_good = dict(reversed(list(good.items())))
            reversed_bad = dict(reversed(list(bad.items())))
            changes = diff(good, bad)
            self.assertEqual(changes, diff(reversed_good, reversed_bad))
            self.assertEqual([c.name for c in changes],
                             sorted(c.name for c in changes))

    def test_identical_snapshots_have_no_changes(self):
        for good, _ in generated_pairs(count=20, seed=3):
            self.assertEqual(diff(good, dict(good)), ())
            self.assertEqual(apply(good, ()), good)


if __name__ == "__main__":
    unittest.main()
