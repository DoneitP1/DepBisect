import unittest

from demo.benchmark_core import measure_case


class CoreBenchmarkTests(unittest.TestCase):
    def test_synthetic_oracles(self):
        for pattern, expected_size in (("sparse", 2), ("dense", 8)):
            with self.subTest(pattern=pattern):
                complete, calls, _ = measure_case(16, pattern, 4096)
                repeated, repeated_calls, _ = measure_case(16, pattern, 4096)
                self.assertEqual(complete.status, "FOUND")
                self.assertTrue(complete.one_minimal)
                self.assertEqual(len(complete.changes), expected_size)
                self.assertEqual(repeated.changes, complete.changes)
                self.assertEqual(repeated_calls, calls)

                limited, calls, _ = measure_case(16, pattern, 8)
                self.assertEqual(limited.status, "PARTIAL")
                self.assertFalse(limited.one_minimal)
                self.assertLessEqual(len(calls), 8)
