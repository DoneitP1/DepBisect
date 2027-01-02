import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome


class SaveReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.good, self.bad = self.root / "good.txt", self.root / "bad.txt"
        self.good.write_bytes(b"a==1\nb==1\n")
        self.bad.write_bytes(b"a==2\nb==2\n")

    def invoke(self, mode, *options, probe):
        args = [mode, str(self.good)]
        if mode == "bisect":
            args.extend([str(self.bad), "--progress"])
        args.extend(["--project", str(self.root), "--wheelhouse", str(self.root),
                     "--execute", "--json-errors", *options, "--test", "python", "test.py"])
        out, err = io.StringIO(), io.StringIO()
        with (patch("depbisect.__main__.Runner", return_value=probe),
              patch("depbisect.__main__.monotonic", return_value=1.0),
              patch("depbisect.core.monotonic", return_value=1.0),
              contextlib.redirect_stdout(out), contextlib.redirect_stderr(err)):
            try:
                code = main(args)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def test_file_matches_stdout_including_non_success_results(self):
        for mode, outcome, expected in [
            ("probe", Outcome.PASS, 0), ("probe", Outcome.FAIL, 1),
            ("probe", Outcome.UNKNOWN, 2), ("bisect", Outcome.FAIL, 0),
            ("bisect", Outcome.UNKNOWN, 2),
        ]:
            def probe(changes):
                if mode == "bisect" and len(changes) < 2:
                    return Outcome.PASS, "baseline"
                return outcome, "observed"

            for options in [(), ("--json",), ("--json", "--report-version", "1")]:
                with self.subTest(mode=mode, outcome=outcome, options=options):
                    target = self.root / "run.json"
                    original = self.invoke(mode, *options, probe=probe)
                    actual = self.invoke(mode, *options, "--save-report", str(target), probe=probe)
                    self.assertEqual(actual, original)
                    self.assertEqual(actual[0], expected)
                    # Human-readable output also saves the full legacy JSON.
                    _, evidence, _ = self.invoke(mode, *(options or ("--json",)), probe=probe)
                    self.assertEqual(target.read_text(encoding="utf-8"), evidence)
                    target.unlink()

    def test_report_includes_candidate_export(self):
        target = self.root / "run.json"
        pins = self.root / "candidate.txt"

        def probe(changes):
            return (Outcome.FAIL, "both") if len(changes) == 2 else (Outcome.PASS, "ok")

        code, out, _ = self.invoke("bisect", "--save-report", str(target), "--json",
                                   "--write-candidate", str(pins), probe=probe)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["candidate_export"]["status"], "WRITTEN")
        self.assertEqual(target.read_text(encoding="utf-8"), out)
        self.assertEqual(pins.read_bytes(), self.bad.read_bytes())

    def test_saved_report_records_effective_non_secret_execution_settings(self):
        target = self.root / "run.json"

        def probe(changes):
            return (Outcome.FAIL, "both") if len(changes) == 2 else (Outcome.PASS, "ok")

        code, out, err = self.invoke(
            "bisect", "--save-report", str(target), "--budget", "10", "--repeats", "2",
            "--timeout", "3.5", "--time-budget", "8", "--pass-codes", "0,10",
            "--fail-codes", "1,20", probe=probe,
        )
        self.assertEqual(code, 0, out + err)
        report = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(report["execution"], {
            "budget": 10,
            "repeats": 2,
            "timeout_seconds": 3.5,
            "time_budget_seconds": 8.0,
            "exit_code_policy": {"pass_codes": [0, 10], "fail_codes": [1, 20]},
        })
        self.assertNotIn(str(self.root), json.dumps(report["execution"]))

    def test_saved_report_records_default_execution_settings(self):
        target = self.root / "defaults.json"

        def probe(changes):
            return (Outcome.FAIL, "both") if len(changes) == 2 else (Outcome.PASS, "ok")

        code, out, err = self.invoke("bisect", "--save-report", str(target), probe=probe)
        self.assertEqual(code, 0, out + err)
        report = json.loads(target.read_text(encoding="utf-8"))
        self.assertEqual(report["execution"], {
            "budget": 64,
            "repeats": 1,
            "timeout_seconds": 120,
            "time_budget_seconds": None,
            "exit_code_policy": {"pass_codes": [0], "fail_codes": [1]},
        })

    def test_invalid_destinations_do_not_start_probes(self):
        target = self.root / "run.json"
        for mode, path, extra in [
            ("probe", self.good, []),
            ("bisect", self.root / "missing" / "run.json", []),
            ("bisect", target, ["--write-candidate", str(target)]),
        ]:
            with self.subTest(path=path):
                code, out, _ = self.invoke(mode, "--save-report", str(path), *extra, probe=self.fail)
                self.assertEqual(code, 2)
                self.assertEqual(json.loads(out)["error"]["category"], "path")
        self.assertEqual(self.good.read_bytes(), b"a==1\nb==1\n")
        self.assertFalse(target.exists())

    def test_file_created_during_probe_is_preserved(self):
        target = self.root / "run.json"

        def probe(changes):
            target.write_bytes(b"other run")
            return Outcome.PASS, "ok"

        code, out, _ = self.invoke("probe", "--save-report", str(target), "--json", probe=probe)
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out)["error"]["category"], "path")
        self.assertEqual(target.read_bytes(), b"other run")
