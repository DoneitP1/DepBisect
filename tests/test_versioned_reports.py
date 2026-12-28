"""CLI contract for consumers that opt in to a specific JSON report version."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome


FIXTURES = Path(__file__).parent / "fixtures" / "reports"
V1 = ["--json", "--report-version", "1"]


class VersionedReports(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.good = Path(temp.name) / "good.txt"
        self.bad = Path(temp.name) / "bad.txt"
        self.good.write_bytes(b"a==1\nb==1\n")
        self.bad.write_bytes(b"a==2\nb==2\n")
        self.execute = ["--project", temp.name, "--wheelhouse", temp.name,
                        "--execute", "--test", "python"]

    def run_cli(self, args, outcomes=()):
        output = io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, \
                patch("depbisect.__main__.monotonic", side_effect=[0, 0.25]), \
                patch("depbisect.core.monotonic", side_effect=[0, 0.25] * 4), \
                contextlib.redirect_stdout(output):
            runner.return_value.side_effect = outcomes
            code = main(args)
        return code, json.loads(output.getvalue())

    def check_report(self, mode, fixture, expected_code, outcomes=(), options=()):
        args = [mode, str(self.good)]
        if mode != "probe":
            args.append(str(self.bad))
        if mode != "diff":
            args.extend(self.execute)
        args.extend(options)
        code, envelope = self.run_cli(args + V1, outcomes)
        self.assertEqual(code, expected_code)
        legacy_code, legacy = self.run_cli(args + ["--json"], outcomes)
        self.assertEqual(legacy_code, code)
        self.assertEqual(envelope, {"report_version": 1, "mode": mode, "payload": legacy})
        self.assertIs(type(envelope["report_version"]), int)
        if mode != "diff":
            runtime = envelope["payload"]["runtime"]
            for field in ("depbisect_version", "python_version", "python_implementation",
                          "os", "architecture"):
                self.assertIsInstance(runtime[field], str)
                runtime[field] = "<variable>"
        expected = json.loads((FIXTURES / f"{fixture}.json").read_text(encoding="utf-8"))
        self.assertEqual(envelope, expected)

    def test_diff(self):
        self.check_report("diff", "diff", 0)
        self.bad.write_bytes(self.good.read_bytes())
        code, envelope = self.run_cli(["diff", str(self.good), str(self.bad), *V1])
        self.assertEqual((code, envelope), (0, {"report_version": 1, "mode": "diff", "payload": []}))

    def test_unknown_probe(self):
        self.check_report("probe", "probe-unknown", 2, [(Outcome.UNKNOWN, "missing wheel")])

    def test_bisect(self):
        trials = [(Outcome.PASS, "ok"), (Outcome.FAIL, "regression")]
        self.check_report("bisect", "bisect-found", 0, trials + [(Outcome.PASS, "ok")] * 2)
        self.check_report("bisect", "bisect-partial", 2, trials, ["--budget", "2"])

    def test_invalid_version_or_missing_json_fails_before_execution(self):
        for options in (["--report-version", "1"], ["--json", "--report-version", "2"]):
            with self.subTest(options=options), patch("depbisect.__main__.Runner") as runner, \
                    contextlib.redirect_stderr(io.StringIO()) as error, \
                    contextlib.redirect_stdout(io.StringIO()) as output, \
                    self.assertRaises(SystemExit) as raised:
                main(["probe", str(self.good), *options, *self.execute])
            self.assertEqual(raised.exception.code, 2)
            self.assertIn("--report-version", error.getvalue())
            self.assertEqual(output.getvalue(), "")
            runner.assert_not_called()

    def test_version_after_separator_belongs_to_the_test(self):
        with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(io.StringIO()) as out:
            runner.return_value.return_value = Outcome.PASS, "ok"
            code = main(["probe", str(self.good), "--json", *self.execute, "--", "--report-version", "1"])
        self.assertEqual(code, 0)
        self.assertEqual(runner.call_args.args[3], ["python", "--report-version", "1"])
        self.assertNotIn("report_version", json.loads(out.getvalue()))
