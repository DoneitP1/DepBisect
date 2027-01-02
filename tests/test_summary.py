import contextlib
import copy
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome, SearchDeadline


class SavedSummary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.good = self.root / "good.txt"
        self.bad = self.root / "bad.txt"
        self.good.write_text("removed==1\n")
        self.bad.write_text("added==2\n")
        self.path = self.root / "private report.json"

    def report(self, outcomes, *, same=False, budget=4, repeats=1):
        output = io.StringIO()
        args = ["bisect", str(self.good), str(self.good if same else self.bad)]
        args += ["--project", str(self.root), "--wheelhouse", str(self.root)]
        args += ["--budget", str(budget), "--repeats", str(repeats)]
        args += ["--execute", "--json", "--test", "python"]
        with (
            patch("depbisect.__main__.Runner") as runner,
            contextlib.redirect_stdout(output),
        ):
            runner.return_value.side_effect = [
                (Outcome(value), "/private/subprocess.log") for value in outcomes
            ]
            main(args)
        return json.loads(output.getvalue())

    def render(self, report):
        self.path.write_text(json.dumps(report))
        output = io.StringIO()
        with (
            patch("depbisect.__main__.Runner") as runner,
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(main(["summarize", str(self.path)]), 0)
            runner.assert_not_called()
        return output.getvalue()

    def test_found_uses_only_public_fields(self):
        report = self.report(["PASS", "FAIL", "PASS", "PASS"])
        report["next_step"] = "private command"
        report["command"] = ["/private/bin/test"]
        text = self.render(report)
        self.assertIn("`FOUND`", text)
        self.assertIn("4 attempts", text)
        self.assertIn("PASS 3, FAIL 1, UNKNOWN 0", text)
        self.assertIn("Reported as 1-minimal", text)
        self.assertIn("Failing subset (2 of 2)", text)
        self.assertIn("| `added` | absent | `2` |", text)
        self.assertIn("| `removed` | `1` | absent |", text)
        self.assertNotIn("private", text)
        self.assertEqual(self.render(report), text)

    def test_partial_distinguishes_unknown_and_skipped_removals(self):
        text = self.render(self.report(["PASS", "FAIL", "UNKNOWN"], budget=3))
        self.assertIn("`PARTIAL`", text)
        self.assertIn("3 attempts", text)
        self.assertIn("UNKNOWN 1", text)
        self.assertIn("UNKNOWN without `added`", text)
        self.assertIn("Budget exhausted before removing `removed`", text)
        self.assertNotIn("private", text)

    def test_boundary_statuses_and_repeats(self):
        for status, report in (
            ("NO_CHANGES", self.report(["PASS"], same=True)),
            ("BASELINE_NOT_PASSING", self.report(["UNKNOWN"])),
            ("REGRESSION_NOT_REPRODUCED", self.report(["PASS", "PASS"])),
        ):
            with self.subTest(status=status):
                text = self.render(report)
                self.assertIn(f"`{status}`", text)
                self.assertNotIn("Reported as 1-minimal", text)
                self.assertNotIn("| Package |", text)
        untested = self.render(self.report([], budget=2, repeats=3))
        self.assertIn("0 attempts", untested)
        self.assertIn("No baseline attempt", untested)
        no_bad = self.render(self.report(["PASS", "PASS"], budget=2, repeats=2))
        self.assertIn("No attempt on the changed snapshot", no_bad)
        mixed = self.render(self.report(["PASS", "PASS", "FAIL", "PASS"], repeats=2))
        self.assertIn("PASS 3, FAIL 1, UNKNOWN 0", mixed)
        self.assertIn("Mixed outcomes", mixed)

    def test_invalid_reports_exit_two_without_echoing_input(self):
        report = self.report(["PASS", "FAIL", "PASS", "PASS"])
        mixed = self.report(
            ["PASS", "PASS", "FAIL", "FAIL"] + ["PASS"] * 4, budget=8, repeats=2
        )
        mixed["trials"][3]["outcome"] = "PASS"
        mixed["summary"]["outcomes"].update(PASS=7, FAIL=1)
        for data in (
            "{invalid",
            "[]",
            "null",
            '{"status": "PASS"}',
            json.dumps(mixed),
            json.dumps(report).replace('"flat"', '"unknown"'),
            json.dumps(report).replace('"flat"', '"uv"', 1),
            json.dumps(report).replace('"removed"', '"ADDED"'),
            json.dumps(dict(report, status="private")),
            json.dumps(dict(report, trials=[None])),
            json.dumps(dict(report, one_minimal=False)),
            json.dumps(dict(report, summary={})),
            json.dumps(dict(report, summary=dict(report["summary"], probes=0))),
            json.dumps(report).replace('"added"', '"/private/cmd"'),
            json.dumps(report).replace('"2"', '"`private`"'),
        ):
            with self.subTest(data=data):
                self.path.write_text(data)
                error, output = io.StringIO(), io.StringIO()
                with (
                    contextlib.redirect_stderr(error),
                    contextlib.redirect_stdout(output),
                    self.assertRaises(SystemExit) as exc,
                ):
                    main(["summarize", str(self.path)])
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("invalid bisect report", error.getvalue())
                self.assertNotIn("private", error.getvalue())
                self.assertEqual(output.getvalue(), "")


class DisjointSummary(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.good = self.root / "good.txt"
        self.bad = self.root / "bad.txt"
        self.good.write_text("".join(f"{name}==1\n" for name in "abcd"))
        self.bad.write_text("".join(f"{name}==2\n" for name in "abcd"))
        self.path = self.root / "private report.json"

    @staticmethod
    def independent(changes):
        selected = {change.name for change in changes}
        return Outcome.FAIL if {"a", "b"} <= selected or {"c", "d"} <= selected else Outcome.PASS

    def report(self, *, budget=64, seconds=None, oracle=None, repeats=1):
        oracle = oracle or self.independent
        args = ["bisect", str(self.good), str(self.bad), "--project", str(self.root),
                "--wheelhouse", str(self.root), "--execute", "--find-disjoint",
                "--budget", str(budget), "--repeats", str(repeats), "--json", "--test", "python"]
        if seconds is None:
            def probe(changes):
                return oracle(changes), "fixture"
            patches = [patch("depbisect.__main__.Runner", return_value=probe)]
        else:
            now = [0]
            deadline = SearchDeadline(seconds, clock=lambda: now[0])
            def probe(changes):
                now[0] += 1
                return oracle(changes), "fixture"
            args += ["--time-budget", str(seconds)]
            patches = [
                patch("depbisect.__main__.SearchDeadline", return_value=deadline),
                patch("depbisect.__main__.Runner", return_value=probe),
            ]
        output = io.StringIO()
        with contextlib.ExitStack() as stack:
            for active in patches:
                stack.enter_context(active)
            stack.enter_context(contextlib.redirect_stdout(output))
            main(args)
        return json.loads(output.getvalue())

    def render(self, report):
        self.path.write_text(json.dumps(report))
        output = io.StringIO()
        with (
            patch("depbisect.__main__.Runner") as runner,
            contextlib.redirect_stdout(output),
        ):
            self.assertEqual(main(["summarize", str(self.path)]), 0)
            runner.assert_not_called()
        return output.getvalue()

    def test_two_verified_groups_and_legacy_report(self):
        report = self.report(budget=8)
        report["next_step"] = "private next step"
        report["command"] = ["/private/command"]
        report["trials"][0]["reason"] = "private output"
        report["disjoint_search"]["note"] = "private note"
        report["disjoint_search"]["groups"][1]["reason"] = "private group reason"
        text = self.render(report)
        self.assertIn("`FOUND`", text)
        self.assertIn("Failing subset (2 of 4)", text)
        self.assertIn("Additional failing group 2 (2 of 4)", text)
        self.assertIn("| `a` | `1` | `2` |", text)
        self.assertIn("| `c` | `1` | `2` |", text)
        self.assertIn("Verified 1-minimal.", text)
        self.assertIn("`RESIDUAL_EMPTY`", text)
        self.assertIn("no residual changes remain", text)
        self.assertIn("passing residuals do not exclude other failures", text)
        self.assertNotIn("private", text)
        self.assertEqual(self.render(report), text)
        legacy = copy.deepcopy(report)
        legacy.pop("disjoint_search")
        legacy_text = self.render(legacy)
        self.assertIn("Failing subset (2 of 4)", legacy_text)
        self.assertNotIn("Additional failing group", legacy_text)
        self.assertNotIn("Disjoint search stop", legacy_text)

    def test_partial_second_group_lists_removals(self):
        skipped = self.render(self.report(budget=6))
        self.assertIn("Additional failing group 2 (2 of 4)", skipped)
        self.assertIn("1-minimality unverified.", skipped)
        self.assertIn("Budget exhausted before removing `a`", skipped)
        self.assertIn("Budget exhausted before removing `b`", skipped)
        self.assertIn("`GROUP_NOT_VERIFIED`", skipped)
        self.assertIn("the last group is not verified", skipped)
        self.assertIn("passing residuals do not exclude other failures", skipped)
        self.assertNotIn("Verified 1-minimal.", skipped)

        def unknown(changes):
            if "".join(change.name for change in changes) == "a":
                return Outcome.UNKNOWN
            return self.independent(changes)

        unknown_text = self.render(self.report(oracle=unknown))
        self.assertIn("Additional failing group 2 (2 of 4)", unknown_text)
        self.assertIn("1-minimality unverified.", unknown_text)
        self.assertIn("UNKNOWN without `b`", unknown_text)
        self.assertIn("`GROUP_NOT_VERIFIED`", unknown_text)
        self.assertNotIn("Budget exhausted before removing", unknown_text)

    def test_deadline_stop_reason_and_partial_group(self):
        verified = self.render(self.report(seconds=5.5))
        self.assertNotIn("Additional failing group", verified)
        self.assertIn("`TIME_BUDGET_EXHAUSTED`", verified)
        self.assertIn("time budget exhausted", verified)
        self.assertIn("passing residuals do not exclude other failures", verified)

        partial = self.render(self.report(seconds=6.5))
        self.assertIn("Additional failing group 2 (2 of 4)", partial)
        self.assertIn("1-minimality unverified.", partial)
        self.assertIn("UNKNOWN without `a`", partial)
        self.assertIn("Budget exhausted before removing `b`", partial)
        self.assertIn("`TIME_BUDGET_EXHAUSTED`", partial)
        self.assertIn("time budget exhausted", partial)

    def test_boundary_report_renders_stop_reason_without_groups(self):
        text = self.render(self.report(oracle=lambda _: Outcome.PASS))
        self.assertIn("`REGRESSION_NOT_REPRODUCED`", text)
        self.assertIn("`FIRST_FAILURE_NOT_ESTABLISHED`", text)
        self.assertIn("no failing group was established", text)
        self.assertIn("passing residuals do not exclude other failures", text)
        self.assertNotIn("Additional failing group", text)

    def test_malformed_group_metadata_is_rejected_without_echo(self):
        base = self.report(budget=6)

        def reject(report):
            self.path.write_text(json.dumps(report))
            error, output = io.StringIO(), io.StringIO()
            with (
                contextlib.redirect_stderr(error),
                contextlib.redirect_stdout(output),
                self.assertRaises(SystemExit) as exc,
            ):
                main(["summarize", str(self.path)])
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("invalid bisect report", error.getvalue())
            self.assertNotIn("private", error.getvalue())
            self.assertEqual(output.getvalue(), "")

        def duplicate_group(report):
            groups = report["disjoint_search"]["groups"]
            groups[1]["changes"] = copy.deepcopy(groups[0]["changes"])
            groups[1]["one_minimal"] = True
            groups[1]["unknown_removals"] = []
            groups[1]["budget_skipped_removals"] = []
            report["disjoint_search"]["remaining_changes"] = []
            report["disjoint_search"]["stop_reason"] = "RESIDUAL_EMPTY"

        def verified_with_removals(report):
            report["disjoint_search"]["groups"][0]["unknown_removals"] = ["c"]

        cases = [
            lambda r: r.__setitem__("disjoint_search", None),
            lambda r: r.__setitem__("disjoint_search", []),
            lambda r: r["disjoint_search"].pop("groups"),
            lambda r: r["disjoint_search"].__setitem__("groups", {}),
            lambda r: r["disjoint_search"].__setitem__("groups", [None]),
            lambda r: r["disjoint_search"].__setitem__("stop_reason", "private"),
            lambda r: r["disjoint_search"].__setitem__("stop_reason", 1),
            lambda r: r["disjoint_search"].pop("stop_reason"),
            lambda r: r["disjoint_search"]["groups"][1].pop("changes"),
            lambda r: r["disjoint_search"]["groups"][1].pop("one_minimal"),
            lambda r: r["disjoint_search"]["groups"][1].pop("unknown_removals"),
            lambda r: r["disjoint_search"]["groups"][1].pop("budget_skipped_removals"),
            lambda r: r["disjoint_search"]["groups"][1].__setitem__("one_minimal", "yes"),
            lambda r: r["disjoint_search"]["groups"][1].__setitem__("one_minimal", 1),
            lambda r: r["disjoint_search"]["groups"][1].__setitem__("changes", []),
            lambda r: r["disjoint_search"]["groups"][1].__setitem__("unknown_removals", "a"),
            lambda r: r["disjoint_search"]["groups"][1].__setitem__("unknown_removals", ["private"]),
            lambda r: r["disjoint_search"]["groups"][1].__setitem__("unknown_removals", ["c"]),
            lambda r: r["disjoint_search"]["groups"][1].__setitem__("budget_skipped_removals", []),
            lambda r: r["disjoint_search"]["groups"][1]["changes"][0].__setitem__("name", "A"),
            lambda r: r["disjoint_search"]["groups"][1]["changes"][0].__setitem__("after", "1"),
            lambda r: r["disjoint_search"]["groups"][0].__setitem__("one_minimal", False),
            lambda r: r["disjoint_search"]["groups"][0].__setitem__("changes", []),
            duplicate_group,
            verified_with_removals,
            lambda r: r["disjoint_search"].__setitem__("remaining_changes", "private"),
            lambda r: r["disjoint_search"].__setitem__(
                "remaining_changes", [{"name": "/private/cmd", "before": None, "after": "2"}]
            ),
            lambda r: r["disjoint_search"].__setitem__("remaining_changes", r["changes"]),
            lambda r: r["disjoint_search"].__setitem__("remaining_changes", []),
            lambda r: r["disjoint_search"].__setitem__("stop_reason", "RESIDUAL_EMPTY"),
            lambda r: r["disjoint_search"].__setitem__("stop_reason", "RESIDUAL_PASS"),
            lambda r: r["disjoint_search"].__setitem__("stop_reason", "FIRST_FAILURE_NOT_ESTABLISHED"),
        ]
        for number, change in enumerate(cases, 1):
            with self.subTest(case=number):
                report = copy.deepcopy(base)
                change(report)
                reject(report)

        for repeats in (1, 2):
            verified = self.report(repeats=repeats)
            self.assertIn("Verified 1-minimal.", self.render(verified))
            group = verified["disjoint_search"]["groups"][1]
            matching = [i for i, trial in enumerate(verified["trials"])
                        if trial["changes"] == group["changes"]]
            self.assertEqual(len(matching), repeats)
            for case in ("missing", "passing", "incomplete", "mixed"):
                if repeats == 1 and case in ("incomplete", "mixed"):
                    continue
                with self.subTest(repeats=repeats, evidence=case):
                    report = copy.deepcopy(verified)
                    trials = report["trials"]
                    counts = report["summary"]["outcomes"]
                    indices = matching if case in ("missing", "passing") else matching[:1]
                    for i in indices:
                        if case in ("missing", "incomplete"):
                            trials[i]["changes"] = []
                        else:
                            trials[i]["outcome"] = "PASS"
                            counts["FAIL"] -= 1
                            counts["PASS"] += 1
                    reject(report)
