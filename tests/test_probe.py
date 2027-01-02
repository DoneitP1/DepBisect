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

    def test_repeats_stable_pass_and_fail(self):
        for outcome, reason, expected in (
            (Outcome.PASS, "test exit 0", 0),
            (Outcome.FAIL, "test exit 1", 1),
        ):
            with self.subTest(outcome=outcome):
                output = io.StringIO()
                # Gaps between pairs must not be included in duration_seconds.
                ticks = [10, 10.25, 20, 20.5, 30, 30.75]
                phases = {"setup": 0.1, "test": 0.2}
                with patch("depbisect.__main__.Runner") as runner, \
                        patch("depbisect.__main__.monotonic", side_effect=ticks), \
                        contextlib.redirect_stdout(output):
                    runner.return_value.side_effect = [
                        ProbeResult(outcome, reason, "test", "test_code", phases)
                        for _ in range(3)
                    ]
                    code = main(self.args("--execute", "--wheelhouse", str(self.root),
                                          "--repeats", "3", "--json"))
                self.assertEqual(code, expected)
                self.assertEqual(runner.return_value.call_count, 3)
                report = json.loads(output.getvalue())
                self.assertEqual(report["status"], outcome.value)
                self.assertEqual(report["reason"], "UNANIMOUS")
                self.assertIsNone(report["phase"])
                self.assertIsNone(report["reason_code"])
                self.assertEqual(report["probes"], 3)
                self.assertEqual(report["repeats"], 3)
                self.assertEqual(report["duration_seconds"], 1.5)
                self.assertAlmostEqual(report["phase_seconds"]["setup"], 0.3)
                self.assertAlmostEqual(report["phase_seconds"]["test"], 0.6)
                expected_counts = {"PASS": 0, "FAIL": 0, "UNKNOWN": 0}
                expected_counts[outcome.value] = 3
                self.assertEqual(report["outcomes"], expected_counts)
                self.assertEqual(len(report["trials"]), 3)
                self.assertEqual([t["duration_seconds"] for t in report["trials"]], [0.25, 0.5, 0.75])
                self.assertEqual(report["inputs"]["snapshot_sha256"], hashlib.sha256(self.data).hexdigest())
                self.assertNotIn("one_minimal", report)

    def test_repeats_mixed_outcomes_aggregate_unknown_and_plain_text(self):
        observations = [
            ProbeResult(Outcome.PASS, "test exit 0", "test", "test_passed", {"test": 0.25}),
            ProbeResult(Outcome.FAIL, "test exit 1", "test", "test_failed", {"test": 0.5}),
            ProbeResult(Outcome.PASS, "test exit 0", "test", "test_passed", {"test": 0.25}),
        ]
        json_output = io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, \
                patch("depbisect.__main__.monotonic", side_effect=[0, 0.25, 10, 10.5, 20, 20.25]), \
                contextlib.redirect_stdout(json_output):
            runner.return_value.side_effect = observations
            code = main(self.args("--execute", "--wheelhouse", str(self.root),
                                  "--repeats", "3", "--json"))
        self.assertEqual(code, 2)
        self.assertEqual(runner.return_value.call_count, 3)
        report = json.loads(json_output.getvalue())
        self.assertEqual(report["status"], "UNKNOWN")
        self.assertEqual(report["reason"], "MIXED_OUTCOMES")
        self.assertIsNone(report["phase"])
        self.assertIsNone(report["reason_code"])
        self.assertEqual(report["probes"], 3)
        self.assertEqual(report["repeats"], 3)
        self.assertEqual(report["outcomes"], {"PASS": 2, "FAIL": 1, "UNKNOWN": 0})
        self.assertEqual(report["duration_seconds"], 1.0)
        self.assertEqual(report["phase_seconds"], {"test": 1.0})
        self.assertEqual([t["outcome"] for t in report["trials"]], ["PASS", "FAIL", "PASS"])
        self.assertEqual([t["reason_code"] for t in report["trials"]],
                         ["test_passed", "test_failed", "test_passed"])

        text_output = io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, \
                patch("depbisect.__main__.monotonic", side_effect=[0, 0.25, 10, 10.5, 20, 20.25]), \
                contextlib.redirect_stdout(text_output):
            runner.return_value.side_effect = observations
            code = main(self.args("--execute", "--wheelhouse", str(self.root), "--repeats", "3"))
        self.assertEqual(code, 2)
        text = text_output.getvalue()
        self.assertIn("Status: UNKNOWN | probes: 3 | probe time: 1.00s", text)
        self.assertIn("Reason: MIXED_OUTCOMES", text)
        self.assertIn("Repeats: 3; outcomes: PASS=2, FAIL=1, UNKNOWN=0", text)
        self.assertIn("PASS    test exit 0 (0.25s)", text)
        self.assertIn("FAIL    test exit 1 (0.50s)", text)

    def test_repeats_unknown_attempt_runs_all_and_reports_details(self):
        cases = (
            (
                [
                    ProbeResult(Outcome.UNKNOWN, "package installation timed out", "install", "timeout",
                                {"setup": 0.2, "install": 0.3}),
                    ProbeResult(Outcome.PASS, "test exit 0", "test", "test_passed",
                                {"setup": 0.1, "install": 0.1, "test": 0.4}),
                    ProbeResult(Outcome.FAIL, "test exit 1", "test", "test_failed",
                                {"setup": 0.1, "install": 0.1, "test": 0.2}),
                ],
                {"PASS": 1, "FAIL": 1, "UNKNOWN": 1},
                {"setup": 0.4, "install": 0.5, "test": 0.6},
            ),
            (
                [
                    ProbeResult(Outcome.UNKNOWN, "environment setup failed", "setup", "subprocess_error",
                                {"setup": 0.25})
                    for _ in range(3)
                ],
                {"PASS": 0, "FAIL": 0, "UNKNOWN": 3},
                {"setup": 0.75},
            ),
        )
        for observations, expected_counts, expected_phases in cases:
            with self.subTest(expected_counts=expected_counts):
                output = io.StringIO()
                with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(output):
                    runner.return_value.side_effect = observations
                    code = main(self.args("--execute", "--allow-index", "--repeats", "3", "--json"))
                self.assertEqual(code, 2)
                self.assertEqual(runner.return_value.call_count, 3)
                report = json.loads(output.getvalue())
                self.assertEqual(report["status"], "UNKNOWN")
                self.assertEqual(report["reason"], "UNKNOWN_ATTEMPT")
                self.assertIsNone(report["phase"])
                self.assertIsNone(report["reason_code"])
                self.assertEqual(report["probes"], 3)
                self.assertEqual(report["outcomes"], expected_counts)
                self.assertEqual(report["trials"][0]["phase"], observations[0].phase)
                self.assertEqual(report["trials"][0]["reason_code"], observations[0].reason_code)
                self.assertEqual(report["trials"][0]["reason"], observations[0][1])
                self.assertEqual(set(report["phase_seconds"]), set(expected_phases))
                for phase, total in expected_phases.items():
                    self.assertAlmostEqual(report["phase_seconds"][phase], total)

    def test_repeats_snapshots_reused_phase_seconds_mapping(self):
        shared = {}
        expected = []

        def oracle(changes):
            shared.clear()
            shared["test"] = len(expected) + 0.25
            expected.append(dict(shared))
            return ProbeResult(Outcome.PASS, "test exit 0", "test", "test_passed", shared)

        output = io.StringIO()
        with patch("depbisect.__main__.Runner", return_value=oracle), contextlib.redirect_stdout(output):
            code = main(self.args("--execute", "--allow-index", "--repeats", "3", "--json"))
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        self.assertEqual([t["phase_seconds"] for t in report["trials"]], expected)
        self.assertAlmostEqual(report["phase_seconds"]["test"], 3.75)

    def test_repeats_uses_fresh_environment_per_attempt(self):
        seen_cwds = []
        seen_venvs = []
        from subprocess import CompletedProcess

        def fake_run(args, *, cwd, env, **kwargs):
            if "check" in args:
                return CompletedProcess(args, 0)
            if "install" in args:
                return CompletedProcess(args, 0)
            marker = Path(cwd) / "marker.txt"
            self.assertFalse(marker.exists())
            marker.write_text("dirty")
            seen_cwds.append(cwd)
            seen_venvs.append(env["VIRTUAL_ENV"])
            return CompletedProcess(args, 0 if len(seen_cwds) % 2 else 1)

        output = io.StringIO()
        with patch("depbisect.runner.venv.EnvBuilder.create"), \
                patch("depbisect.runner.subprocess.run", side_effect=fake_run), \
                contextlib.redirect_stdout(output):
            code = main(self.args("--execute", "--wheelhouse", str(self.root),
                                  "--repeats", "3", "--json"))
        self.assertEqual(code, 2)
        self.assertEqual(len(seen_cwds), 3)
        self.assertEqual(len(set(seen_cwds)), 3)
        self.assertEqual(len(set(seen_venvs)), 3)
        report = json.loads(output.getvalue())
        self.assertEqual(report["probes"], 3)
        self.assertEqual(report["outcomes"], {"PASS": 2, "FAIL": 1, "UNKNOWN": 0})
        self.assertEqual(report["reason"], "MIXED_OUTCOMES")

    def test_explicit_repeats_one_preserves_default_json_and_exit(self):
        default_out, one_out = io.StringIO(), io.StringIO()
        for buf, extra_opts in ((default_out, ()), (one_out, ("--repeats", "1"))):
            with patch("depbisect.__main__.Runner") as runner, \
                    patch("depbisect.__main__.monotonic", side_effect=[10, 10.5]), \
                    contextlib.redirect_stdout(buf):
                runner.return_value.return_value = ProbeResult(
                    Outcome.PASS, "test exit 0", "test", "test_passed", {"test": 0.5})
                code = main(self.args("--execute", "--wheelhouse", str(self.root), *extra_opts, "--json"))
            self.assertEqual(code, 0)
        default_report = json.loads(default_out.getvalue())
        one_report = json.loads(one_out.getvalue())
        self.assertEqual(one_report, default_report)
        for absent in ("repeats", "outcomes", "trials"):
            self.assertNotIn(absent, one_report)

    def test_repeats_invalid_values_rejected_without_probing(self):
        for value, message in (("0", "repeats"), ("-2", "repeats"), ("1.5", "invalid int")):
            with self.subTest(value=value):
                error = io.StringIO()
                with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stderr(error):
                    with self.assertRaises(SystemExit) as exc:
                        main(self.args("--execute", "--allow-index", "--repeats", value))
                self.assertEqual(exc.exception.code, 2)
                self.assertIn(message, error.getvalue())
                runner.assert_not_called()

        json_out = io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(json_out):
            with self.assertRaises(SystemExit) as exc:
                main(self.args("--execute", "--allow-index", "--repeats", "0", "--json-errors"))
        self.assertEqual(exc.exception.code, 2)
        payload = json.loads(json_out.getvalue())
        self.assertEqual(payload["error"]["category"], "usage")
        self.assertIn("repeats", payload["error"]["message"])
        runner.assert_not_called()

    def test_repeats_save_report_and_report_version(self):
        target = self.root / "probe_report.json"
        output = io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(output):
            runner.return_value.side_effect = [
                (Outcome.FAIL, "test exit 1"),
                (Outcome.FAIL, "test exit 1"),
            ]
            code = main(self.args("--execute", "--wheelhouse", str(self.root),
                                  "--repeats", "2", "--json", "--report-version", "1",
                                  "--save-report", str(target)))
        self.assertEqual(code, 1)
        envelope = json.loads(output.getvalue())
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), envelope)
        self.assertEqual(envelope["mode"], "probe")
        self.assertEqual(envelope["report"]["status"], "FAIL")
        self.assertEqual(envelope["report"]["reason"], "UNANIMOUS")
        self.assertEqual(envelope["report"]["probes"], 2)


if __name__ == "__main__":
    unittest.main()
