import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import patch

from depbisect.core import Outcome
from depbisect.runner import Runner

ROOT = Path(__file__).resolve().parent.parent


class StdinTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.project = self.root / "project"
        self.project.mkdir()

    def test_prompting_test_reads_eof_instead_of_the_callers_input(self):
        (self.project / "check.py").write_text('input("Continue? ")\n', encoding="utf-8")
        pins = self.root / "empty.txt"
        pins.touch()
        result = subprocess.run(
            [sys.executable, "-m", "depbisect", "probe", str(pins), "--project", str(self.project),
             "--wheelhouse", str(self.root), "--execute", "--json", "--test", "python", "check.py"],
            cwd=ROOT, input="yes\n", capture_output=True, text=True, timeout=120,
        )
        # The unhandled EOFError makes Python exit with 1, which stays a failing test.
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual((report["phase"], report["reason_code"]), ("test", "test_failed"))

    def test_every_phase_runs_without_the_callers_stdin(self):
        runner = Runner({"example": "1.0"}, self.project, self.root, ["python", "check.py"], 10,
                        python=Path(sys.executable))
        with patch("depbisect.runner.subprocess.run", return_value=CompletedProcess([], 0)) as run:
            self.assertEqual(runner(()), (Outcome.PASS, "test exit 0"))
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual([next(word for word in ("venv", "install", "check", "check.py") if word in command)
                          for command in commands], ["venv", "install", "check", "check.py"])
        self.assertEqual([call.kwargs.get("stdin") for call in run.call_args_list],
                         [subprocess.DEVNULL] * 4)

    def test_timeout_still_applies_after_eof(self):
        (self.project / "check.py").write_text(
            "import sys, time\nsys.stdin.read()\ntime.sleep(60)\n", encoding="utf-8")
        real_run = subprocess.run

        def run(args, **kwargs):
            if args[-1] != "check.py":
                return CompletedProcess(args, 0)
            return real_run([sys.executable, *args[1:]], **kwargs)

        runner = Runner({}, self.project, None, ["python", "check.py"], 2)
        with patch("depbisect.runner.venv.EnvBuilder.create"), \
                patch("depbisect.runner.subprocess.run", side_effect=run):
            result = runner(())
        self.assertEqual(result, (Outcome.UNKNOWN, "test command timed out"))
        self.assertEqual((result.phase, result.reason_code), ("test", "timeout"))


if __name__ == "__main__":
    unittest.main()
