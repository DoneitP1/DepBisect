import contextlib
import copy
import io
import json
from pathlib import Path
import pickle
from subprocess import CalledProcessError, CompletedProcess, TimeoutExpired
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome
from depbisect.runner import ProbeResult, Runner


class ProbeCodes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.good = self.root / "good.txt"
        self.bad = self.root / "bad.txt"
        self.good.write_text("example==1\n")
        self.bad.write_text("example==2\n")

    def report(self, args, calls, *, setup_error=None):
        out, err = io.StringIO(), io.StringIO()
        with patch("depbisect.runner.venv.EnvBuilder.create", side_effect=setup_error), \
                patch("depbisect.runner.subprocess.run", side_effect=calls), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main([*args, "--project", str(self.root), "--wheelhouse", str(self.root),
                         "--execute", "--json", "--test", "python", "private.py"])
        self.assertNotIn("private", out.getvalue() + err.getvalue())
        return code, json.loads(out.getvalue())

    def test_runner_pair_survives_copy_and_pickle(self):
        runner = Runner({"example": "1"}, self.root, None, ["python", "test.py"], 10)
        with patch("depbisect.runner.venv.EnvBuilder.create"), \
                patch("depbisect.runner.subprocess.run", return_value=CompletedProcess([], 1)):
            result = runner(())
        for restore in (copy.copy, copy.deepcopy, lambda pair: pickle.loads(pickle.dumps(pair))):
            with self.subTest(restore=restore):
                restored = restore(result)
                self.assertEqual(restored, (Outcome.UNKNOWN, "package installation failed"))
                self.assertEqual((restored.phase, restored.reason_code), ("install", "install_failed"))
                self.assertEqual(list(restored.phase_seconds), ["setup", "install"])
                self.assertEqual(restored.phase_seconds, result.phase_seconds)

    def test_result_without_phase_times_survives_copy_and_pickle(self):
        result = ProbeResult(Outcome.PASS, "test exit 0", "test", "test_passed")
        for restore in (copy.copy, copy.deepcopy, lambda pair: pickle.loads(pickle.dumps(pair))):
            with self.subTest(restore=restore):
                restored = restore(result)
                self.assertEqual(restored, (Outcome.PASS, "test exit 0"))
                self.assertEqual(restored.phase_seconds, {})
        copied = copy.deepcopy(ProbeResult(Outcome.PASS, "test exit 0", "test", "test_passed", {"test": 1.0}))
        self.assertEqual(copied.phase_seconds, {"test": 1.0})

    def test_single_probe(self):
        ok, failed = CompletedProcess([], 0), CompletedProcess([], 1)
        timeout = TimeoutExpired("private command", 5, stderr=b"private output")
        for calls, phase, reason_code, status, reason in [
            ([failed], "install", "install_failed", "UNKNOWN", "package installation failed"),
            ([ok, failed], "dependency_check", "inconsistent_dependencies", "UNKNOWN",
             "dependency constraints are inconsistent"),
            ([ok, ok, ok], "test", "test_passed", "PASS", "test exit 0"),
            ([ok, ok, failed], "test", "test_failed", "FAIL", "test exit 1"),
            ([ok, ok, CompletedProcess([], 3)], "test", "unexpected_exit", "UNKNOWN",
             "test exit 3 (expected 0 or 1)"),
            ([timeout], "install", "timeout", "UNKNOWN", "package installation timed out"),
            ([ok, timeout], "dependency_check", "timeout", "UNKNOWN", "dependency check timed out"),
            ([ok, ok, timeout], "test", "timeout", "UNKNOWN", "test command timed out"),
            ([ok, ok, FileNotFoundError(2, "private error", "/private/oracle")], "test",
             "test_command_not_found", "UNKNOWN", "test command executable not found"),
            ([ok, ok, PermissionError(13, "private error", "/private/oracle")], "test",
             "os_error", "UNKNOWN", "PermissionError"),
            ([ok, ok, OSError(5, "private I/O error", "/private/oracle")], "test",
             "os_error", "UNKNOWN", "OSError"),
            ([FileNotFoundError(2, "private error", "/private/python")], "install",
             "os_error", "UNKNOWN", "FileNotFoundError"),
            ([ok, FileNotFoundError(2, "private error", "/private/python")], "dependency_check",
             "os_error", "UNKNOWN", "FileNotFoundError"),
        ]:
            with self.subTest(reason=reason):
                code, report = self.report(["probe", str(self.good)], calls)
                self.assertEqual(code, {"PASS": 0, "FAIL": 1, "UNKNOWN": 2}[status])
                self.assertEqual((report["status"], report["reason"]), (status, reason))
                self.assertEqual((report["phase"], report["reason_code"]), (phase, reason_code))

    def test_missing_test_working_directory_is_still_generic_io_error(self):
        ok = CompletedProcess([], 0)
        count = 0

        def run(args, *, cwd, **kwargs):
            nonlocal count
            count += 1
            if count == 3:
                raise FileNotFoundError(2, "private error", str(cwd))
            return ok

        code, report = self.report(["probe", str(self.good)], run)
        self.assertEqual(code, 2)
        self.assertEqual(report["status"], "UNKNOWN")
        self.assertEqual(report["reason"], "FileNotFoundError")
        self.assertEqual((report["phase"], report["reason_code"]), ("test", "os_error"))

    def test_setup_failure_does_not_expose_exception_details(self):
        for error, reason, reason_code in [
            (OSError("private"), "OSError", "os_error"),
            (CalledProcessError(1, "private"), "CalledProcessError", "subprocess_error"),
            (TimeoutExpired("private", 5), "environment setup timed out", "timeout"),
        ]:
            with self.subTest(reason=reason):
                code, report = self.report(["probe", str(self.good)], [], setup_error=error)
                self.assertEqual(code, 2)
                self.assertEqual(report["reason"], reason)
                self.assertEqual((report["phase"], report["reason_code"]), ("setup", reason_code))

    def test_progress_keeps_each_trial_code(self):
        ok, failed = CompletedProcess([], 0), CompletedProcess([], 1)
        _, report = self.report(["bisect", str(self.good), str(self.bad), "--progress"],
                                [ok, ok, ok, ok, failed])
        self.assertEqual([(t["outcome"], t["phase"], t["reason_code"]) for t in report["trials"]],
                         [("PASS", "test", "test_passed"),
                          ("UNKNOWN", "dependency_check", "inconsistent_dependencies")])
        self.assertEqual(report["summary"]["unknown_reasons"],
                         {"dependency constraints are inconsistent": 1})
