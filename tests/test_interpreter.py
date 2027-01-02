import contextlib
import io
import json
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from depbisect import lockfiles
from depbisect.__main__ import main
from depbisect.core import Outcome
from depbisect.runner import _PYTHON_INFO, Runner, inspect_python


class InterpreterTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "test project"
        self.project.mkdir()
        self.pins = self.root / "empty.txt"
        self.pins.touch()
        self.args = ["--project", str(self.project), "--wheelhouse", temp.name,
                     "--json", "--test", "python", "check.py"]

    def rejected(self, args, reason):
        errors = io.StringIO()
        with (contextlib.redirect_stderr(errors), patch("depbisect.__main__.Runner") as runner,
              self.assertRaises(SystemExit) as exc):
            main(args + self.args)
        self.assertEqual(exc.exception.code, 2)
        self.assertIn(reason, errors.getvalue())
        self.assertNotIn("private output", errors.getvalue())
        runner.assert_not_called()

    def test_checks_permissions_and_path_before_execution(self):
        probe = ["probe", str(self.pins), "--python"]
        with patch("subprocess.run") as run:
            self.rejected(probe + [sys.executable], "--execute")
            for path in (self.root, self.root / "missing"):
                self.rejected(probe + [str(path), "--execute"], "--python")
            run.assert_not_called()

    def test_failed_interpreter_check_is_an_input_error(self):
        args = ["probe", str(self.pins), "--execute", "--python", sys.executable]
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("python", 1)):
            self.rejected(args, "timed out")
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 0, b"private output")):
            self.rejected(args, "--python")

    def test_interpreter_without_ensurepip_is_rejected_before_any_probe(self):
        info = [[3, 12, 3, "final"], "3.12.3", "CPython", "Linux", "x86_64", False]
        for command in (["probe", str(self.pins)], ["bisect", str(self.pins), str(self.pins)]):
            with self.subTest(command[0]), patch("subprocess.run", return_value=subprocess.CompletedProcess(
                    [], 0, json.dumps(info).encode())):
                self.rejected(command + ["--execute", "--python", sys.executable], "ensurepip")

    def test_interpreter_check_reports_whether_ensurepip_can_be_imported(self):
        hidden = "import sys\nsys.modules['ensurepip'] = None\n"
        for prefix, available in (("", True), (hidden, False)):
            with self.subTest(available=available):
                result = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", prefix + _PYTHON_INFO],
                                        capture_output=True, text=True, check=True, timeout=60)
                self.assertIs(json.loads(result.stdout)[5], available)

    def test_supported_interpreter_passes_the_check(self):
        info, runtime = inspect_python(Path(sys.executable), 60)
        self.assertEqual(info, tuple(sys.version_info[:4]))
        self.assertEqual(runtime["python_version"], platform.python_version())

    def test_selected_python_setup_failure_never_falls_back(self):
        python = self.root / "other python"
        runner = Runner({}, self.project, self.root, ["python", "check.py"], 10, python=python)
        with patch("subprocess.run", return_value=subprocess.CompletedProcess([], 1)) as run:
            result = runner(())
        self.assertEqual(result, (Outcome.UNKNOWN, "environment setup failed"))
        self.assertEqual((result.phase, result.reason_code), ("setup", "subprocess_error"))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0][0], str(python))
        self.assertIn("venv", run.call_args.args[0])
        self.assertEqual(run.call_args.kwargs["timeout"], 10)

    def test_real_interpreter_creates_a_fresh_environment(self):
        (self.project / "check.py").write_text(
            "import os, sys\n"
            "from pathlib import Path\n"
            "assert sys.prefix != sys.base_prefix\n"
            "assert Path(sys.prefix).samefile(os.environ['VIRTUAL_ENV'])\n"
        )
        with (patch("venv.EnvBuilder.create", side_effect=AssertionError("used host Python")),
              contextlib.redirect_stdout(io.StringIO()) as out):
            code = main(["probe", str(self.pins), "--execute", "--python", sys.executable] + self.args)
        self.assertEqual(code, 0, out.getvalue())
        report = json.loads(out.getvalue())
        self.assertEqual(report["runtime"]["python_version"], platform.python_version())
        self.assertEqual((report["phase"], report["reason_code"]), ("test", "test_passed"))
        self.assertNotIn(sys.executable, out.getvalue())

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_range_and_report_use_selected_interpreter(self):
        fixture = Path(__file__).parent / "fixtures/good.uv.lock"
        lock = self.root / "uv.lock"
        lock.write_text(fixture.read_text().replace(">=3.11", ">=3.10,<3.11"))
        probe = ["probe", str(lock), "--execute", "--python", sys.executable]
        self.rejected(probe, "does not satisfy uv lock range")
        bad = self.root / "other.lock"
        bad.write_text(
            lock.read_text()
            .replace('version = "3.10"', 'version = "3.11"')
            .replace("idna-3.10-py3-none-any.whl", "idna-3.11-py3-none-any.whl")
        )
        args = ["bisect", str(lock), str(bad), "--python", sys.executable, "--execute"]
        self.rejected(args, "does not satisfy uv lock range")
        selected = [[3, 10, 8, "final"], "3.10.8", "CPython", "Linux", "aarch64", True]
        with (patch("subprocess.run", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps(selected).encode())) as inspect,
              patch("depbisect.__main__.Runner") as runner,
              contextlib.redirect_stdout(io.StringIO()) as out):
            runner.return_value.side_effect = lambda changes: (
                Outcome.FAIL if changes else Outcome.PASS, "test")
            code = main(args + self.args)
        self.assertEqual(code, 0)
        inspect.assert_called_once()
        report = json.loads(out.getvalue())
        self.assertEqual(report["runtime"]["python_version"], "3.10.8")
        self.assertEqual(report["runtime"]["architecture"], "aarch64")
        self.assertEqual(runner.call_args.kwargs["python"], Path(sys.executable))
