import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome
from depbisect.reports import envelope, unwrap
from depbisect.runner import ProbeResult

FIXTURES = Path(__file__).parent / "fixtures" / "reports"
CASES = {
    "diff": ("diff", (), (), 4),
    "probe-pass": ("probe", ("PASS",), (), 4),
    "probe-fail": ("probe", ("FAIL",), (), 4),
    "probe-unknown": ("probe", ("UNKNOWN",), (), 4),
    "bisect-found": ("bisect", ("PASS", "FAIL", "PASS", "PASS"), (), 4),
    "bisect-partial": ("bisect", ("PASS", "FAIL", "UNKNOWN"), (), 3),
    "bisect-unknown": ("bisect", ("UNKNOWN",), (), 4),
}


def request(case, *, versioned, extra=(), more=(), json_output=True, save_report=None):
    """Run one case; stdout is parsed only when JSON output was requested."""
    mode, outcomes, options, budget = CASES[case]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        good, bad = root / "good.txt", root / "bad.txt"
        good.write_bytes(b"removed==1\n")
        bad.write_bytes(b"added==2\n")
        args = [mode, str(good)]
        if mode != "probe":
            args.append(str(bad))
        args.extend(options)
        args.extend(more)
        if json_output:
            args.append("--json")
        if save_report is not None:
            args.extend(["--save-report", str(save_report)])
        if versioned:
            args.extend(["--report-version", "1"])
        if mode != "diff":
            if mode == "bisect":
                args.extend(["--budget", str(budget)])
            args.extend(["--project", str(root), "--wheelhouse", str(root), "--execute",
                         "--test", "python", "test.py", *extra])
        output = io.StringIO()
        errors = io.StringIO()
        with (
            patch("depbisect.__main__.Runner") as runner,
            patch("depbisect.__main__.monotonic", return_value=10.0),
            patch("depbisect.core.monotonic", return_value=10.0),
            patch("depbisect.__main__.platform.python_version", return_value="3.12.0"),
            patch("depbisect.__main__.platform.python_implementation", return_value="CPython"),
            patch("depbisect.__main__.platform.system", return_value="Linux"),
            patch("depbisect.__main__.platform.machine", return_value="x86_64"),
            patch("depbisect.__main__.__version__", "0.5.0"),
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(errors),
        ):
            results = {
                "PASS": (Outcome.PASS, "test exit 0", "test_passed"),
                "FAIL": (Outcome.FAIL, "test exit 1", "test_failed"),
                "UNKNOWN": (Outcome.UNKNOWN, "test exit 2", "unexpected_exit"),
            }
            runner.return_value.side_effect = [
                ProbeResult(outcome, reason, "test", code, {"test": 0.0})
                for outcome, reason, code in (results[o] for o in outcomes)
            ]
            try:
                exit_code = main(args)
            except SystemExit as exc:
                exit_code = exc.code
        command = runner.call_args.args[3] if runner.called else None
        stdout = output.getvalue()
        observed = json.loads(stdout) if json_output else stdout
        return exit_code, observed, errors.getvalue(), command


def fixture_subset(test, wanted, actual):
    """Contract fixtures lock existing keys, types and values; new keys can be added."""
    test.assertIs(type(actual), type(wanted))
    if isinstance(wanted, dict):
        for key, value in wanted.items():
            test.assertIn(key, actual)
            fixture_subset(test, value, actual[key])
    elif isinstance(wanted, list):
        test.assertEqual(len(wanted), len(actual))
        for expected, observed in zip(wanted, actual):
            fixture_subset(test, expected, observed)
    else:
        test.assertEqual(wanted, actual)


class VersionedReportTests(unittest.TestCase):
    def test_envelope_and_legacy_payload_fixtures(self):
        for case, (mode, _, _, _) in CASES.items():
            with self.subTest(case):
                legacy_code, legacy, legacy_errors, _ = request(case, versioned=False)
                versioned_code, result, errors, _ = request(case, versioned=True)
                self.assertEqual((versioned_code, errors), (legacy_code, legacy_errors))
                self.assertIs(type(result["schema_version"]), int)
                self.assertEqual(result["schema_version"], 1)
                self.assertEqual(result["mode"], mode)
                self.assertEqual(result["report"], legacy)
                fixture_subset(self, json.loads((FIXTURES / f"{case}.json").read_bytes()), result)

    def test_version_rejected_before_running_probes_and_json_error_kept(self):
        for options in (["--report-version", "2", "--json"],
                        ["--report-version", "1"],
                        ["--report-version", "abc", "--json"]):
            with self.subTest(options):
                out, err = io.StringIO(), io.StringIO()
                with patch("depbisect.__main__.Runner") as runner, \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                        self.assertRaises(SystemExit) as caught:
                    main(["probe", "unused.txt", "--project", ".", "--test", "python",
                          *options, "--json-errors"])
                self.assertEqual(caught.exception.code, 2)
                self.assertEqual(set(json.loads(out.getvalue())), {"error"})
                self.assertIn("report-version", json.loads(out.getvalue())["error"]["message"])
                runner.assert_not_called()
                self.assertEqual(err.getvalue(), "")

    def test_forwarded_report_option_is_not_consumed(self):
        code, report, _, command = request("probe-pass", versioned=False,
                                          extra=("--", "--report-version", "1"))
        self.assertEqual(code, 0)
        self.assertNotIn("schema_version", report)
        self.assertEqual(command, ["python", "test.py", "--report-version", "1"])
        code, report, _, command = request("probe-pass", versioned=True,
                                          extra=("--", "--report-version", "2"))
        self.assertEqual(code, 0)
        self.assertEqual(report["schema_version"], 1)
        self.assertEqual(command, ["python", "test.py", "--report-version", "2"])

    def test_v1_diff_reports_reject_non_list_payloads(self):
        stats = {
            "additions": 0,
            "removals": 0,
            "version_changes": 1,
            "role_only_changes": 0,
            "total": 1,
        }
        for payload in ({}, stats, {"changes": []}):
            with self.subTest(payload=payload):
                with self.assertRaisesRegex(ValueError, "invalid report payload"):
                    envelope("diff", payload)
                with self.assertRaisesRegex(ValueError, "invalid report payload"):
                    unwrap({"schema_version": 1, "mode": "diff", "report": payload}, mode="diff")
        self.assertEqual(envelope("diff", []), {
            "schema_version": 1, "mode": "diff", "report": [],
        })

    def test_summarize_reads_both_formats_and_rejects_invalid_envelope(self):
        _, valid, _, _ = request("bisect-found", versioned=True)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "report.json"
            def render(document):
                target.write_text(json.dumps(document), encoding="utf-8")
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(main(["summarize", str(target)]), 0)
                return out.getvalue()
            self.assertEqual(render(valid), render(valid["report"]))
            self.assertIn("FOUND", render(valid))
            for invalid in ({**valid, "schema_version": 99}, {**valid, "schema_version": True},
                            {**valid, "mode": "probe"}, {**valid, "report": []}):
                target.write_text(json.dumps(invalid), encoding="utf-8")
                with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
                    main(["summarize", str(target)])
                self.assertEqual(caught.exception.code, 2)

    def test_saved_report_is_versioned_without_json_stdout(self):
        for case in ("probe-pass", "probe-fail", "probe-unknown",
                     "bisect-found", "bisect-partial", "bisect-unknown"):
            with self.subTest(case):
                code, versioned, errors, _ = request(case, versioned=True)
                with tempfile.TemporaryDirectory() as tmp:
                    target = Path(tmp) / "run.json"
                    saved_code, text, saved_errors, _ = request(
                        case, versioned=True, json_output=False, save_report=target)
                    saved = json.loads(target.read_text(encoding="utf-8"))
                # Exit status and stderr evidence are unchanged by saving a report.
                self.assertEqual((saved_code, saved_errors), (code, errors))
                self.assertEqual(saved, versioned)
                self.assertEqual(saved["schema_version"], 1)
                # The terminal keeps its human-readable output instead of the report.
                with self.assertRaises(ValueError):
                    json.loads(text)
                self.assertIn("Status:", text)

    def test_saved_report_without_version_stays_legacy_without_json_stdout(self):
        code, legacy, _, _ = request("bisect-found", versioned=False)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "run.json"
            saved_code, text, _, _ = request("bisect-found", versioned=False,
                                             json_output=False, save_report=target)
            saved = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual((saved_code, saved), (code, legacy))
        self.assertNotIn("schema_version", saved)
        self.assertIn("FOUND", text)

    def test_version_still_needs_a_json_destination(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good, bad = root / "good.txt", root / "bad.txt"
            good.write_bytes(b"removed==1\n")
            bad.write_bytes(b"added==2\n")
            out, err = io.StringIO(), io.StringIO()
            with patch("depbisect.__main__.Runner") as runner, \
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                    self.assertRaises(SystemExit) as caught:
                main(["diff", str(good), str(bad), "--report-version", "1", "--json-errors"])
            self.assertEqual(caught.exception.code, 2)
            self.assertEqual(set(json.loads(out.getvalue())), {"error"})
            self.assertIn("report-version", json.loads(out.getvalue())["error"]["message"])
            self.assertEqual(err.getvalue(), "")
            runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
