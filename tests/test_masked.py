"""A passing update can conceal a failing dependency combination."""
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


CHANGES = tuple(Change(name, "1", "2") for name in "abc")


def oracle(outcomes):
    def probe(changes):
        key = "".join(c.name for c in changes)
        return outcomes.get(key, Outcome.PASS), "fixture"
    return probe


class MaskedScanTests(unittest.TestCase):
    def test_cancelling_update_reuses_removals_even_at_exact_budget(self):
        probe = oracle({"ab": Outcome.FAIL})
        default = isolate(CHANGES, probe)
        self.assertEqual(default.status, "REGRESSION_NOT_REPRODUCED")
        self.assertEqual(len(default.trials), 2)
        result = isolate(CHANGES, probe, scan_masked=True, budget=6)
        self.assertEqual(result.status, "FOUND")
        self.assertTrue(result.one_minimal)
        self.assertEqual(result.changes, CHANGES[:2])
        self.assertEqual(result.boundary_evidence, "OBSERVED_PASS")
        self.assertEqual(result.masked_scan.stop_reason, "FAILURE_FOUND")
        self.assertEqual(result.masked_scan.attempted, 4)
        self.assertEqual(["".join(c.name for c in t.changes) for t in result.trials],
                         ["", "abc", "a", "b", "c", "ab"])

    def test_all_pass_and_no_proper_subset(self):
        for changes, count in ((CHANGES, 6), (CHANGES[:1], 0)):
            result = isolate(changes, oracle({}), scan_masked=True, budget=count + 2)
            self.assertEqual(result.status, "REGRESSION_NOT_REPRODUCED")
            self.assertEqual(result.masked_scan.stop_reason, "ALL_SUBSETS_TESTED")
            self.assertEqual(result.masked_scan.attempted, count)
            self.assertEqual(result.masked_scan.unknown, 0)
            self.assertEqual(len(result.trials), count + 2)

    def test_unknown_removal_does_not_prove_minimality(self):
        probe = oracle({"b": Outcome.UNKNOWN, "ab": Outcome.FAIL})
        result = isolate(CHANGES, probe, scan_masked=True)
        self.assertEqual(result.status, "PARTIAL")
        self.assertFalse(result.one_minimal)
        self.assertEqual(result.unknown_removals, ("a",))
        self.assertEqual(result.masked_scan.unknown, 1)

    def test_mixed_repeats_never_establish_a_failure_or_pass(self):
        answers = iter([Outcome.FAIL, Outcome.PASS])
        def probe(changes):
            return (next(answers) if changes == CHANGES[:1] else Outcome.PASS), "fixture"
        result = isolate(CHANGES, probe, scan_masked=True, repeats=2)
        self.assertEqual(result.status, "REGRESSION_NOT_REPRODUCED")
        self.assertEqual(result.masked_scan.unknown, 1)
        self.assertEqual(result.masked_scan.stop_reason, "ALL_SUBSETS_TESTED")
        self.assertEqual(len(result.trials), 16)

    def test_no_repeat_group_started_without_room(self):
        changes = tuple(Change(f"dep{i}", "1", "2") for i in range(1000))
        result = isolate(changes, oracle({}), scan_masked=True, repeats=2, budget=7)
        self.assertEqual(result.status, "REGRESSION_NOT_REPRODUCED")
        self.assertEqual(result.masked_scan.stop_reason, "BUDGET_EXHAUSTED")
        self.assertEqual(result.masked_scan.attempted, 1)
        self.assertEqual(result.masked_scan.unknown, 0)
        self.assertEqual(len(result.trials), 6)

    def test_late_failure_is_unknown_and_scan_stops(self):
        now = [0]
        def probe(changes):
            now[0] += 1
            return oracle({"a": Outcome.FAIL})(changes)
        deadline = SearchDeadline(4.5, clock=lambda: now[0])
        result = isolate(CHANGES, probe, scan_masked=True, deadline=deadline, repeats=2)
        self.assertEqual(result.status, "REGRESSION_NOT_REPRODUCED")
        self.assertEqual(result.masked_scan.stop_reason, "TIME_BUDGET_EXHAUSTED")
        self.assertEqual(result.masked_scan.attempted, 1)
        self.assertEqual(result.masked_scan.unknown, 1)
        self.assertEqual(len(result.trials), 5)

    def test_search_modes_cannot_be_combined(self):
        with self.assertRaisesRegex(ValueError, "mutually exclusive"):
            isolate(CHANGES, oracle({}), find_disjoint=True, scan_masked=True)

    def test_other_boundaries_follow_the_ordinary_search(self):
        for outcomes, options in (({"": Outcome.FAIL}, {}), ({"abc": Outcome.UNKNOWN}, {}),
                                  ({"abc": Outcome.FAIL}, {}), ({}, {"budget": 2, "repeats": 2})):
            probe = oracle(outcomes)
            default = isolate(CHANGES, probe, **options)
            result = isolate(CHANGES, probe, scan_masked=True, **options)
            self.assertIsNone(result.masked_scan)
            self.assertEqual(result.status, default.status)
            self.assertEqual([t.changes for t in result.trials], [t.changes for t in default.trials])

    def test_reports_exit_codes_and_candidate_export(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good, bad = root / "good.txt", root / "bad.txt"
            export, saved = root / "candidate.txt", root / "report.json"
            good.write_text("a==1\nb==1\nc==1\n")
            bad.write_text("a==2\nb==2\nc==2\n")
            def run(outcomes, expected, *options):
                out = io.StringIO()
                with patch("depbisect.__main__.Runner", return_value=oracle(outcomes)), contextlib.redirect_stdout(out):
                    code = main(["bisect", str(good), str(bad), "--project", directory,
                                 "--wheelhouse", directory, "--execute", *options,
                                 "--test", "python", "fixture.py"])
                self.assertEqual(code, expected)
                return out.getvalue()

            self.assertNotIn("masked_scan", json.loads(run({}, 2, "--json")))
            found = run({"ab": Outcome.FAIL}, 0, "--scan-masked", "--json", "--write-candidate", str(export))
            self.assertEqual(json.loads(found)["masked_scan"]["stop_reason"], "FAILURE_FOUND")
            self.assertEqual(export.read_text(), "a==2\nb==2\nc==1\n")
            saved.write_text(found)
            self.assertIn("Masked scan", summarize(saved))
            malformed = json.loads(found)
            malformed["masked_scan"]["stop_reason"] = "free text"
            saved.write_text(json.dumps(malformed))
            with self.assertRaisesRegex(ValueError, "invalid bisect report"):
                summarize(saved)
            incomplete = run({}, 2, "--scan-masked", "--budget", "2")
            self.assertIn("BUDGET_EXHAUSTED", incomplete)
            self.assertIn("--budget", incomplete)
            unknown = json.loads(run({"a": Outcome.UNKNOWN}, 2, "--scan-masked", "--json"))
            self.assertIn("UNKNOWN", unknown["next_step"])
            self.assertIn("passed", run({}, 2, "--scan-masked"))
