import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome
from depbisect.runner import ExitCodePolicy, Runner


class ExitPolicyTests(unittest.TestCase):
    def test_policy_validation_and_defaults(self):
        policy = ExitCodePolicy()
        self.assertEqual(policy.classify(0)[0], Outcome.PASS)
        self.assertEqual(policy.classify(1)[0], Outcome.FAIL)
        self.assertEqual(policy.classify(-9)[0], Outcome.UNKNOWN)
        for passed, failed in (((), (1,)), ((2,), (2,)), ((-1,), (1,)),
                               ((True,), (2,)), ((256,), (1,))):
            with self.subTest(passed=passed, failed=failed), self.assertRaises(ValueError):
                ExitCodePolicy(passed, failed)

    def test_only_test_command_uses_policy(self):
        with tempfile.TemporaryDirectory() as folder:
            policy = ExitCodePolicy((2, 7), (0, 3))
            runner = Runner({"demo": "1"}, Path(folder), None, ["python"], 10,
                            exit_policy=policy)
            for codes, outcome, phase in (
                ([2], Outcome.UNKNOWN, "install"),
                ([0, 2], Outcome.UNKNOWN, "dependency_check"),
                ([0, 0, 7], Outcome.PASS, "test"),
                ([0, 0, 3], Outcome.FAIL, "test"),
                ([0, 0, -9], Outcome.UNKNOWN, "test"),
                ([0, 0, subprocess.TimeoutExpired([], 1)], Outcome.UNKNOWN, "test"),
            ):
                results = [c if isinstance(c, Exception) else subprocess.CompletedProcess([], c)
                           for c in codes]
                with self.subTest(codes=codes), \
                     patch("depbisect.runner.subprocess.run", side_effect=[subprocess.CompletedProcess([], 0), *results]):
                    result = runner(())
                    self.assertEqual(result[0], outcome)
                    self.assertEqual(result.phase, phase)

    def test_cli_rejects_invalid_mapping_before_runner(self):
        with tempfile.TemporaryDirectory() as folder:
            snapshot = Path(folder) / "snapshot.txt"
            snapshot.touch()
            base = ["probe", str(snapshot), "--project", folder, "--wheelhouse", folder,
                    "--execute", "--json-errors", "--test", "python"]
            for extra in (["--pass-codes", "1"], ["--pass-codes", "0,,2"],
                          ["--fail-codes=-9"], ["--fail-codes", "256"],
                          ["--pass-codes", "²"]):
                with self.subTest(extra=extra), patch("depbisect.__main__.Runner") as runner, \
                     contextlib.redirect_stdout(io.StringIO()) as out, self.assertRaises(SystemExit) as exc:
                    main(base + extra)
                self.assertEqual(exc.exception.code, 2)
                runner.assert_not_called()
                self.assertEqual(json.loads(out.getvalue())["error"]["category"], "usage")

    def test_cli_custom_policy_metadata_and_outcome(self):
        with tempfile.TemporaryDirectory() as folder:
            snapshot = Path(folder) / "snapshot.txt"
            snapshot.touch()
            base = ["probe", str(snapshot), "--project", folder, "--wheelhouse", folder,
                    "--execute", "--json", "--pass-codes", "7,2", "--fail-codes", "3",
                    "--test", "python"]
            with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(io.StringIO()) as out:
                runner.return_value.return_value = (Outcome.FAIL, "test exit 3")
                self.assertEqual(main(base), 1)
            policy = runner.call_args.kwargs["exit_policy"]
            self.assertEqual(policy.passed, {7, 2})
            self.assertEqual(json.loads(out.getvalue())["runtime"]["pass_codes"], [2, 7])
