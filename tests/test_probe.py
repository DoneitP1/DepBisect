import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect import lockfiles
from depbisect.__main__ import main
from depbisect.core import Outcome
from depbisect.runner import ProbeResult


class SingleProbe(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.snapshot = self.root / "candidate.txt"
        self.data = b"\xef\xbb\xbfFoo_bar==2\r\n"
        self.snapshot.write_bytes(self.data)

    def args(self, *options):
        return ["probe", str(self.snapshot), "--project", str(self.root),
                *options, "--test", "python", "--", "-m", "pytest", "-q"]

    def test_all_outcomes_one_call_and_raw_snapshot_provenance(self):
        for outcome, reason, expected in (
            (Outcome.PASS, "test exit 0", 0),
            (Outcome.FAIL, "test exit 1", 1),
            (Outcome.UNKNOWN, "dependency check timed out", 2),
        ):
            with self.subTest(outcome=outcome):
                output = io.StringIO()
                with patch("depbisect.__main__.Runner") as runner, \
                        patch("depbisect.__main__.monotonic", side_effect=[10, 10.5]), \
                        contextlib.redirect_stdout(output):
                    runner.return_value.return_value = (outcome, reason)
                    code = main(self.args("--execute", "--wheelhouse", str(self.root), "--json"))
                self.assertEqual(code, expected)
                runner.assert_called_once_with({"foo-bar": "2"}, self.root, self.root,
                                               ["python", "-m", "pytest", "-q"], 120, False,
                                               project_subdir=None)
                runner.return_value.assert_called_once_with(())
                report = json.loads(output.getvalue())
                self.assertEqual(report["status"], outcome.value)
                self.assertEqual(report["reason"], reason)
                self.assertEqual(report["probes"], 1)
                self.assertEqual(report["duration_seconds"], 0.5)
                self.assertEqual(report["inputs"]["snapshot_sha256"], hashlib.sha256(self.data).hexdigest())
                self.assertEqual(report["inputs"]["snapshot"]["packages"], 1)
                self.assertEqual(report["runtime"]["index_mode"], "offline")
                self.assertNotIn("pytest", output.getvalue())

    def test_phase_times_are_reported_next_to_the_total(self):
        output = io.StringIO()
        phases = {"setup": 0.25, "install": 0.125}
        with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(output):
            runner.return_value.return_value = ProbeResult(
                Outcome.UNKNOWN, "package installation timed out", "install", "timeout", phases)
            self.assertEqual(main(self.args("--execute", "--allow-index", "--json")), 2)
        report = json.loads(output.getvalue())
        self.assertEqual(report["phase_seconds"], phases)
        self.assertGreaterEqual(report["duration_seconds"], 0)

    def test_plain_text_and_explicit_index_permission(self):
        output = io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(output):
            runner.return_value.return_value = (Outcome.FAIL, "test exit 1")
            code = main(self.args("--execute", "--allow-index", "--timeout", "0.25"))
        self.assertEqual(code, 1)
        runner.assert_called_once_with({"foo-bar": "2"}, self.root, None,
                                       ["python", "-m", "pytest", "-q"], 0.25, True,
                                       project_subdir=None)
        runner.return_value.assert_called_once_with(())
        self.assertIn("Status: FAIL | probes: 1", output.getvalue())
        self.assertIn("Reason: test exit 1", output.getvalue())

    def test_installed_metadata_verification_is_opt_in(self):
        with patch("depbisect.__main__.Runner") as runner, \
                contextlib.redirect_stdout(io.StringIO()):
            runner.return_value.return_value = (Outcome.PASS, "test exit 0")
            self.assertEqual(main(self.args("--execute", "--allow-index",
                                            "--verify-installed-pins")), 0)
        self.assertTrue(runner.call_args.kwargs["verify_installed_pins"])

    def test_explicit_flat_lock_suffix(self):
        self.snapshot = self.root / "candidate.lock"
        self.snapshot.write_bytes(self.data)
        output = io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(output):
            runner.return_value.return_value = (Outcome.FAIL, "test exit 1")
            self.assertEqual(main(self.args("--input-format", "flat", "--execute",
                                            "--wheelhouse", str(self.root), "--json")), 1)
        self.assertEqual(runner.call_args.args[0], {"foo-bar": "2"})
        runner.return_value.assert_called_once_with(())
        self.assertEqual(json.loads(output.getvalue())["inputs"]["snapshot"]["format"], "flat")

    def test_execution_guards(self):
        for options, message in (
            (("--wheelhouse", str(self.root)), "--execute"),
            (("--execute",), "--wheelhouse"),
            (("--execute", "--wheelhouse", str(self.root / "missing")), "must be a directory"),
            (("--execute", "--allow-index", "--timeout", "nan"), "finite"),
            (("--execute", "--allow-index", "--timeout", "0"), "finite"),
        ):
            with self.subTest(options=options):
                error = io.StringIO()
                with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stderr(error):
                    with self.assertRaises(SystemExit) as exc:
                        main(self.args(*options))
                self.assertEqual(exc.exception.code, 2)
                self.assertIn(message, error.getvalue())
                runner.assert_not_called()

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_uv_projection_and_runtime_guard(self):
        self.snapshot = self.root / "candidate.lock"
        fixture = Path(__file__).parent / "fixtures/good.uv.lock"
        original = fixture.read_bytes()
        self.snapshot.write_bytes(original)
        output = io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(output):
            runner.return_value.return_value = (Outcome.PASS, "test exit 0")
            self.assertEqual(main(self.args("--execute", "--wheelhouse", str(self.root), "--json")), 0)
        self.assertEqual(runner.call_args.args[0], {"certifi": "2025.8.3", "idna": "3.10"})
        runner.return_value.assert_called_once_with(())
        report = json.loads(output.getvalue())
        self.assertEqual(report["inputs"]["snapshot_sha256"], hashlib.sha256(original).hexdigest())
        self.assertIn("not uv sync", report["reproducibility_note"])
        self.snapshot = self.root / "candidate.txt"
        self.snapshot.write_bytes(original)
        with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(io.StringIO()):
            runner.return_value.return_value = (Outcome.PASS, "test exit 0")
            self.assertEqual(main(self.args("--input-format", "uv", "--execute",
                                            "--wheelhouse", str(self.root))), 0)
        runner.return_value.assert_called_once_with(())
        self.snapshot = self.root / "candidate.lock"
        self.snapshot.write_bytes(original.replace(b">=3.11", b">=99.0", 1))
        error = io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stderr(error):
            with self.assertRaises(SystemExit) as exc:
                main(self.args("--execute", "--allow-index"))
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("does not satisfy uv lock range", error.getvalue())
        runner.assert_not_called()


if __name__ == "__main__":
    unittest.main()
