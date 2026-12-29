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
    def run_bisect(self, *options):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good, bad = root / "good.txt", root / "bad.txt"
            good.write_text("a==1\nb==1\n")
            bad.write_text("a==2\nb==2\n")
            stdout, stderr = io.StringIO(), io.StringIO()
            starts = []

            def probe(changes):
                starts.append(stderr.getvalue().splitlines())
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

    def test_json_progress_matches_actual_trials(self):
        default, _, _ = self.run_bisect()
        report, lines, starts = self.run_bisect("--progress-json")
        self.assertEqual(default, report)
        events = [json.loads(line) for line in lines]
        self.assertEqual(len(events), 2 * len(report["trials"]))
        for index, trial in enumerate(report["trials"]):
            fields = {"attempt": index + 1, "candidate_size": len(trial["changes"])}
            self.assertEqual(json.loads(starts[index][-1]), {"event": "start", **fields})
            self.assertEqual(events[2 * index + 1], {
                "event": "finish", **fields, "outcome": trial["outcome"],
                "reason_code": trial["reason_code"],
            })

        partial, lines, _ = self.run_bisect("--progress-json", "--budget", "2")
        self.assertEqual(partial["status"], "PARTIAL")
        self.assertEqual(len(lines), 4)

    def test_progress_is_opt_in(self):
        default, lines, _ = self.run_bisect()
        enabled, _, _ = self.run_bisect("--progress")
        self.assertEqual(lines, [])
        self.assertEqual(default, enabled)
