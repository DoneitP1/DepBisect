import contextlib
import io
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main


class TimeoutValidation(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.good = self.root / "good.txt"
        self.bad = self.root / "bad.txt"
        self.good.write_text("pkg==1\n")
        self.bad.write_text("pkg==2\n")

    def _run(self, timeout):
        output = io.StringIO()
        err = io.StringIO()
        with (
            patch("depbisect.__main__.Runner") as runner,
            contextlib.redirect_stdout(output),
            contextlib.redirect_stderr(err),
        ):
            try:
                code = main([
                    "bisect", str(self.good), str(self.bad),
                    "--project", str(self.root),
                    "--wheelhouse", str(self.root),
                    "--execute",
                    "--timeout", str(timeout),
                    "--test", "python", "test.py",
                ])
            except SystemExit as exc:
                return exc.code, err.getvalue(), runner
            return code, err.getvalue(), runner

    def test_rejects_non_finite_and_nonpositive(self):
        for value in ("nan", "inf", "-inf", "0", "-1", "0.0"):
            with self.subTest(value=value):
                code, err, runner = self._run(value)
                self.assertEqual(code, 2)
                self.assertIn("positive finite", err)
                runner.assert_not_called()

    def test_accepts_finite_positive_fractional(self):
        code, err, runner = self._run("0.5")
        # Runner is constructed; isolate will call it, but we only care that
        # validation passed and the timeout value reached the constructor.
        self.assertNotEqual(code, 2)
        runner.assert_called_once()
        self.assertEqual(runner.call_args.args[4], 0.5)

    def test_accepts_default_and_integer(self):
        for value in ("120", "1"):
            with self.subTest(value=value):
                code, err, runner = self._run(value)
                self.assertNotEqual(code, 2)
                runner.assert_called_once()
                self.assertTrue(math.isfinite(runner.call_args.args[4]))
                self.assertGreater(runner.call_args.args[4], 0)


if __name__ == "__main__":
    unittest.main()
