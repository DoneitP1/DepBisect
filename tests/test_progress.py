import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome
from depbisect.runner import ProbeResult


class ProgressTests(unittest.TestCase):
    def run_bisect(self, *options, observations=None):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good, bad = root / "good.txt", root / "bad.txt"
            good.write_text("a==1\nb==1\n")
            bad.write_text("a==2\nb==2\n")
            stdout, stderr = io.StringIO(), io.StringIO()
            starts = []

            def probe(changes):
                starts.append(stderr.getvalue().splitlines())
                if observations is not None:
                    return observations[len(starts) - 1]
                if len(changes) == 2:
                    return ProbeResult(Outcome.FAIL, "test exit 1", "test", "test_failed",
                                       {"setup": 0.125, "test": 0.25})
                return Outcome.PASS, "test exit 0"

            # Leave gaps between probes so the total excludes time spent searching.
            ticks = [1, 1.25, 2, 2.5, 3, 3.75, 4, 5]
            with patch("depbisect.core.monotonic", side_effect=ticks) as clock, \
                    patch("depbisect.__main__.Runner", return_value=probe), \
                    contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                main(["bisect", str(good), str(bad), "--project", directory,
                      "--wheelhouse", directory, "--execute", "--json", *options,
                      "--test", "python", "private_test.py"])
            self.assertEqual(clock.call_count, 2 * len(starts))
            self.assertNotIn("private_test.py", stdout.getvalue())
            return json.loads(stdout.getvalue()), stderr.getvalue().splitlines(), starts

    def test_cached_minimality_checks_are_silent(self):
        report, lines, starts = self.run_bisect("--progress", "--budget", "8")
        self.assertEqual(report["status"], "FOUND")
        self.assertEqual(report["summary"]["probes"], 4)
        self.assertEqual([t["duration_seconds"] for t in report["trials"]], [0.25, 0.5, 0.75, 1.0])
        self.assertEqual(report["summary"]["total_probe_seconds"], 2.5)
        # A probe that returns a plain pair has no phase times.
        self.assertEqual([t["phase_seconds"] for t in report["trials"]],
                         [{}, {"setup": 0.125, "test": 0.25}, {}, {}])
        self.assertEqual(report["summary"]["total_phase_seconds"], {"setup": 0.125, "test": 0.25})
        self.assertEqual(len(starts), 4)
        expected = []
        for i, size in enumerate((0, 2, 1, 1), 1):
            label = f"Probe {i}/8 (changes={size})"
            expected.append(f"{label} started")
            self.assertEqual(starts[i - 1], expected)
            result = "FAIL: test exit 1" if size == 2 else "PASS: test exit 0"
            expected.append(f"{label} {result}")
        self.assertEqual(lines, expected)

    def test_budget_does_not_emit_phantom_probes(self):
        report, lines, starts = self.run_bisect("--progress", "--budget", "2")
        self.assertEqual(report["status"], "PARTIAL")
        self.assertEqual(report["summary"]["total_probe_seconds"], 0.75)
        self.assertEqual(len(report["trials"]), 2)
        self.assertEqual(len(starts), 2)
        self.assertEqual(len(lines), 4)
        self.assertEqual(lines[-1], "Probe 2/2 (changes=2) FAIL: test exit 1")

    def test_progress_is_opt_in(self):
        default, lines, _ = self.run_bisect()
        enabled, _, _ = self.run_bisect("--progress")
        self.assertEqual(lines, [])
        self.assertEqual(default, enabled)

    def test_phase_totals_count_repeats_but_not_skipped_candidates(self):
        passed = ProbeResult(Outcome.PASS, "test exit 0", "test", "test_passed",
                             {"setup": 0.125, "dependency_check": 0.0, "test": 0.0625})
        failed = ProbeResult(Outcome.FAIL, "test exit 1", "test", "test_failed",
                             {"setup": 0.25, "install": 0.125, "dependency_check": 0.0, "test": 0.25})
        report, _, _ = self.run_bisect("--repeats", "2", "--budget", "5",
                                       observations=[passed, passed, failed, failed])
        self.assertEqual(report["summary"]["probes"], 4)
        self.assertEqual(report["summary"]["total_probe_seconds"], 2.5)
        self.assertEqual(report["summary"]["total_phase_seconds"],
                         {"setup": 0.75, "install": 0.25, "dependency_check": 0.0, "test": 0.625})

    def test_phase_totals_stop_at_timed_out_phase(self):
        timeout = ProbeResult(Outcome.UNKNOWN, "install timed out", "install", "install_timeout",
                              {"setup": 0.0625, "install": 0.125})
        report, _, _ = self.run_bisect(observations=[timeout])
        self.assertEqual(report["summary"]["total_phase_seconds"], {"setup": 0.0625, "install": 0.125})
        self.assertEqual(report["summary"]["total_probe_seconds"], 0.25)

    def test_phase_totals_are_empty_when_no_repeat_group_fits(self):
        report, _, _ = self.run_bisect("--repeats", "3", "--budget", "2", observations=[])
        self.assertEqual(report["summary"]["probes"], 0)
        self.assertEqual(report["summary"]["total_phase_seconds"], {})
