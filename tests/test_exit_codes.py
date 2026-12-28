import contextlib
import io
import json
from pathlib import Path
import subprocess
from subprocess import CompletedProcess, TimeoutExpired
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome
from depbisect.runner import Runner


class ExitCodes(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.good = self.root / "good.txt"
        self.bad = self.root / "bad.txt"
        self.good.write_text("demo==1\n")
        self.bad.write_text("demo==2\n")

    def outcome(self, *results, **codes):
        """Run one probe whose install, pip check and test give these results."""
        runner = Runner({"demo": "1"}, self.project, self.root, ["python", "test.py"], 10, **codes)
        results = [r if isinstance(r, Exception) else CompletedProcess([], r) for r in results]
        with patch("depbisect.runner.venv.EnvBuilder.create"), \
                patch("depbisect.runner.subprocess.run", side_effect=results):
            return runner(())

    def run_cli(self, mode, *options, outcomes=()):
        snapshots = [self.good, self.bad] if mode == "bisect" else [self.good]
        output, errors = io.StringIO(), io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(output), \
                contextlib.redirect_stderr(errors):
            runner.return_value.side_effect = outcomes
            try:
                code = main([mode, *map(str, snapshots), "--project", str(self.project), "--execute",
                             "--wheelhouse", str(self.root), "--json", *options, "--test", "python", "test.py"])
            except SystemExit as exc:
                code = exc.code
        return code, runner, output.getvalue(), errors.getvalue()

    def test_defaults_are_unchanged(self):
        self.assertEqual(self.outcome(0, 0, 0), (Outcome.PASS, "test exit 0"))
        self.assertEqual(self.outcome(0, 0, 1), (Outcome.FAIL, "test exit 1"))
        self.assertEqual(self.outcome(0, 0, 5), (Outcome.UNKNOWN, "test exit 5 (expected 0 or 1)"))

    def test_custom_codes_replace_the_defaults(self):
        codes = {"pass_codes": {0, 5}, "fail_codes": {2}}
        self.assertEqual(self.outcome(0, 0, 0, **codes), (Outcome.PASS, "test exit 0"))
        self.assertEqual(self.outcome(0, 0, 5, **codes), (Outcome.PASS, "test exit 5"))
        self.assertEqual(self.outcome(0, 0, 2, **codes), (Outcome.FAIL, "test exit 2"))
        self.assertEqual(self.outcome(0, 0, 1, **codes), (Outcome.UNKNOWN, "test exit 1 (expected 0, 5 or 2)"))

    def test_other_phases_signals_and_timeouts_stay_unknown(self):
        codes = {"pass_codes": {1, 9}, "fail_codes": {0, 2}}
        self.assertEqual(self.outcome(1, **codes), (Outcome.UNKNOWN, "package installation failed"))
        self.assertEqual(self.outcome(0, 2, **codes), (Outcome.UNKNOWN, "dependency constraints are inconsistent"))
        self.assertEqual(self.outcome(0, 0, TimeoutExpired("test", 10), **codes),
                         (Outcome.UNKNOWN, "test command timed out"))
        # subprocess reports a test killed by signal 9 as -9.
        self.assertEqual(self.outcome(0, 0, -9, **codes)[0], Outcome.UNKNOWN)
        self.assertEqual(self.outcome(subprocess.SubprocessError(), **codes)[0], Outcome.UNKNOWN)

    def test_cli_passes_the_mapping_and_reports_it(self):
        for mode, outcomes in (
            ("probe", [(Outcome.PASS, "test exit 5")]),
            ("bisect", [(Outcome.PASS, "test exit 5"), (Outcome.FAIL, "test exit 2")]),
        ):
            with self.subTest(mode=mode):
                code, runner, output, _ = self.run_cli(
                    mode, "--pass-codes", "5,0", "--fail-codes", "2", outcomes=outcomes)
                self.assertEqual(code, 0)
                self.assertEqual(runner.call_args.kwargs, 
                                 {"project_subdir": None, "pass_codes": {0, 5}, "fail_codes": {2}})
                runtime = json.loads(output)["runtime"]
                self.assertEqual((runtime["pass_codes"], runtime["fail_codes"]), ([0, 5], [2]))

    def test_cli_report_has_no_mapping_by_default(self):
        _, _, output, _ = self.run_cli("probe", outcomes=[(Outcome.PASS, "test exit 0")])
        self.assertNotIn("pass_codes", json.loads(output)["runtime"])

    def test_real_probe_maps_codes_in_a_project_subdirectory(self):
        package = self.project / "packages" / "app"
        package.mkdir(parents=True)
        # The code tells whether the test ran in the copied package.
        (package / "test.py").write_text(
            "import pathlib, sys\n"
            "sys.exit(7 if pathlib.Path('data.txt').is_file() and sys.argv[1:] == ['ok'] else 3)\n")
        (package / "data.txt").touch()
        self.good.write_text("")
        for argument, status, code in (("ok", "PASS", 0), ("no", "FAIL", 1)):
            with self.subTest(status=status):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    result = main(["probe", str(self.good), "--project", str(self.project), "--project-subdir",
                                   "packages/app", "--wheelhouse", str(self.root), "--execute", "--json",
                                   "--pass-codes", "7", "--fail-codes", "3", "--test", "python", "test.py", argument])
                report = json.loads(output.getvalue())
                self.assertEqual((report["status"], report["reason"]), (status, f"test exit {7 if code == 0 else 3}"))
                self.assertEqual(result, code)

    def test_cli_rejects_overlaps_and_malformed_codes(self):
        for options, message in (
            (("--pass-codes", "0,1"), "must not share a code: 1"),
            (("--fail-codes", "2,0"), "must not share a code: 0"),
            (("--pass-codes", "3,4", "--fail-codes", "4,3"), "must not share a code: 3, 4"),
            *((("--pass-codes", text), "from 0 to 255") for text in ("", "0,", "x", "1.5", "+1", "0 5", "256", "²")),
            (("--fail-codes=-9",), "from 0 to 255"),
        ):
            for mode in ("probe", "bisect"):
                with self.subTest(mode=mode, options=options):
                    code, runner, _, errors = self.run_cli(mode, *options)
                    self.assertEqual(code, 2)
                    self.assertIn(message, errors)
                    runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
