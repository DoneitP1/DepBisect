"""Atomic changes stay together in probes, evidence and residual searches."""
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


CHANGES = (Change("a-lib", "1", None), Change("b", "1", "2"),
           Change("c", None, "1"), Change("d", "1", "2"))
GROUPS = (("c", "A_lib"), ("b", "d"))


def names(candidate):
    return tuple(c.name for c in candidate)


class AtomicGroupsTests(unittest.TestCase):
    def test_migration_with_non_adjacent_members_and_singletons(self):
        def probe(candidate):
            selected = names(candidate)
            self.assertEqual("a-lib" in selected, "c" in selected)
            self.assertEqual(candidate, tuple(c for c in CHANGES if c in candidate))
            return (Outcome.FAIL if "c" in selected else Outcome.PASS), "fixture"

        result = isolate(CHANGES, probe, atomic_groups=GROUPS[:1])
        self.assertEqual(names(result.changes), ("a-lib", "c"))
        self.assertTrue(result.one_minimal)
        self.assertEqual(result.atomic_groups, (("a-lib", "c"),))

        def independent(candidate):
            return (Outcome.FAIL if "c" in names(candidate) else Outcome.PASS), "fixture"

        self.assertEqual(names(isolate(CHANGES, independent).changes), ("c",))

    def test_independent_failures_share_repeat_budget_and_cache(self):
        def probe(candidate):
            return (Outcome.FAIL if candidate else Outcome.PASS), "fixture"

        result = isolate(CHANGES, probe, atomic_groups=GROUPS, budget=8, repeats=2, find_disjoint=True)
        self.assertEqual([names(t.changes) for t in result.trials],
                         [()] * 2 + [names(CHANGES)] * 2 + [("b", "d")] * 2 + [("a-lib", "c")] * 2)
        self.assertEqual(result.disjoint_search.stop_reason, "RESIDUAL_EMPTY")
        self.assertTrue(all(g.one_minimal for g in result.disjoint_search.groups))
        self.assertEqual(len(result.disjoint_search.groups), 2)

    def test_unknown_and_budget_record_whole_units(self):
        def probe(candidate):
            if not candidate:
                return Outcome.PASS, "fixture"
            return (Outcome.FAIL if candidate == CHANGES else Outcome.UNKNOWN), "fixture"

        result = isolate(CHANGES, probe, atomic_groups=GROUPS, budget=3, find_disjoint=True)
        self.assertEqual(result.status, "PARTIAL")
        self.assertFalse(result.one_minimal)
        self.assertEqual(result.unknown_removals, ("a-lib+c",))
        self.assertEqual(result.budget_skipped_removals, ("b+d",))
        self.assertEqual(result.disjoint_search.stop_reason, "GROUP_NOT_VERIFIED")
        self.assertEqual(result.disjoint_search.remaining_changes, CHANGES)

    def test_deadline_interrupts_a_whole_group_check(self):
        now = [0]
        deadline = SearchDeadline(2.5, clock=lambda: now[0])

        def probe(candidate):
            now[0] += 1
            return (Outcome.FAIL if candidate else Outcome.PASS), "fixture"

        result = isolate(CHANGES, probe, atomic_groups=GROUPS, deadline=deadline, find_disjoint=True)
        self.assertEqual(result.status, "PARTIAL")
        self.assertEqual(result.unknown_removals, ("a-lib+c",))
        self.assertEqual(result.budget_skipped_removals, ("b+d",))
        self.assertEqual(result.disjoint_search.stop_reason, "TIME_BUDGET_EXHAUSTED")

    def test_invalid_groups_never_probe(self):
        for groups in ([()], [("b",)], ["bc"], [("a-lib", "A.lib")],
                       [("c", "missing")], [("b", "c"), ("c", "d")], [("b", "")]):
            with self.subTest(groups=groups), self.assertRaises(ValueError):
                isolate(CHANGES, lambda _: self.fail("unexpected probe"), atomic_groups=groups)

    def test_cli_scope_and_saved_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good, bad, saved = (root / n for n in ("good", "bad", "report.json"))
            good.write_text("a-lib==1\nb==1\nd==1\n")
            bad.write_text("b==2\nc==1\nd==2\n")
            args = ["bisect", str(good), str(bad), "--project", directory,
                    "--wheelhouse", directory, "--execute", "--atomic-group", "c,A_lib",
                    "--atomic-group", "b,d", "--test", "python"]
            with patch("depbisect.__main__._prepare_runner") as prepare, \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main(args + ["--include", "c"])
            prepare.assert_not_called()

            def probe(candidate):
                return (Outcome.FAIL if candidate else Outcome.PASS), "fixture"

            for budget, expected in ((2, 2), (4, 0)):
                out = io.StringIO()
                with patch("depbisect.__main__.Runner", return_value=probe), contextlib.redirect_stdout(out):
                    self.assertEqual(main(args + ["--budget", str(budget), "--json"]), expected)
                report = json.loads(out.getvalue())
                self.assertEqual(report["atomic_groups"], [["a-lib", "c"], ["b", "d"]])
                self.assertEqual(report["minimality_unit"], "group")
                saved.write_text(out.getvalue())
                markdown = summarize(saved)
                self.assertIn("group-level", markdown)
                if budget == 2:
                    self.assertIn("a-lib+c", markdown)
                else:
                    self.assertIn("b+d", markdown)
                    report["atomic_groups"] = [["b", "c"]]
                    saved.write_text(json.dumps(report))
                    with self.assertRaises(ValueError):
                        summarize(saved)
