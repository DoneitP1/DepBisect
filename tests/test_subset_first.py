"""Compare actual probe sequences for the two reduction orders."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Change, Outcome, SearchDeadline, isolate


CHANGES = tuple(Change(name, "1", "2") for name in "abcdefgh")


def names(changes):
    return "".join(c.name for c in changes)


class SubsetFirstTests(unittest.TestCase):
    def test_reduction_orders(self):
        # Each expected pair gives the selected changes and real execution count.
        cases = (
            ("independent", lambda s: "a" in s or "h" in s, ("h", 5), ("a", 5)),
            ("interacting", lambda s: {"b", "g"} <= s, ("bg", 14), ("bg", 18)),
            # c hides the failure of a, but cannot hide the d+h interaction.
            ("masked", lambda s: ("a" in s and "c" not in s) or {"d", "h"} <= s,
             ("dh", 12), ("a", 6)),
        )
        for label, fails, default, subset in cases:
            for options, expected in (({}, default), ({"subset_first": True}, subset)):
                with self.subTest(case=label, options=options):
                    calls = []

                    def probe(candidate):
                        selected = names(candidate)
                        calls.append(selected)
                        return (Outcome.FAIL if fails(set(selected)) else Outcome.PASS), label

                    result = isolate(CHANGES, probe, **options)
                    self.assertEqual(result.status, "FOUND")
                    self.assertEqual((names(result.changes), len(calls)), expected)
                    self.assertEqual([names(t.changes) for t in result.trials], calls)
                    self.assertEqual(len(calls), len(set(calls)))

    def test_deadline_during_subset_does_not_establish_a_failure(self):
        calls = []
        deadline = SearchDeadline(2.5, clock=lambda: len(calls))

        def probe(candidate):
            calls.append(names(candidate))
            return (Outcome.FAIL if candidate else Outcome.PASS), "test"

        result = isolate(CHANGES, probe, deadline=deadline, subset_first=True)
        self.assertEqual(calls, ["", "abcdefgh", "abcd"])
        self.assertEqual(result.status, "PARTIAL")
        self.assertEqual(result.changes, CHANGES)
        self.assertEqual(result.trials[-1].outcome, Outcome.UNKNOWN)
        self.assertEqual(result.budget_skipped_removals, tuple("abcdefgh"))

    def test_cli_applies_order_to_each_disjoint_group_under_one_budget(self):
        def probe(candidate):
            return (Outcome.FAIL if candidate else Outcome.PASS), "test"

        with tempfile.TemporaryDirectory() as directory:
            good, bad = Path(directory) / "good.txt", Path(directory) / "bad.txt"
            good.write_text("a==1\nb==1\nc==1\n")
            bad.write_text("a==2\nb==2\nc==2\n")
            argv = ["bisect", str(good), str(bad), "--project", directory,
                    "--wheelhouse", directory, "--execute", "--find-disjoint",
                    "--repeats", "2", "--budget", "13", "--json"]
            for flags, expected, stop in (
                ([], ["c", "b", "a"], "RESIDUAL_EMPTY"),
                (["--subset-first"], ["a", "b"], "BUDGET_EXHAUSTED"),
            ):
                with self.subTest(flags=flags):
                    out = io.StringIO()
                    with (
                        patch("depbisect.__main__.Runner", return_value=probe),
                        contextlib.redirect_stdout(out),
                    ):
                        code = main([*argv, *flags, "--test", "python"])
                    self.assertEqual(code, 0)
                    report = json.loads(out.getvalue())
                    if flags:
                        self.assertEqual(report["summary"]["strategy"], "subset-first")
                    else:
                        self.assertNotIn("strategy", report["summary"])
                    self.assertEqual(report["summary"]["probes"], 12)
                    search = report["disjoint_search"]
                    self.assertEqual([g["changes"][0]["name"] for g in search["groups"]], expected)
                    self.assertEqual(search["stop_reason"], stop)
