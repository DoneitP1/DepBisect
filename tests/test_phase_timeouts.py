import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Change, Outcome, SearchDeadline, isolate
from depbisect.runner import Runner

PHASES = ("install", "dependency_check", "test")


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


class PhaseTimeoutTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.good, self.bad = self.root / "good.txt", self.root / "bad.txt"
        self.good.write_text("pkg==1.0\n")
        self.bad.write_text("pkg==2.0\n")

    def probe(self, timeout=10, *, durations=(0, 0, 0), deadline=None, clock=None, **phase_timeouts):
        """Run one probe with fake subprocesses. Return its result and the limit of each phase."""
        limits = []

        def run(args, **kwargs):
            # With a deadline the environment is created by a subprocess too.
            if "venv" in args:
                return subprocess.CompletedProcess(args, 0)
            duration = durations[len(limits)]
            limits.append(kwargs["timeout"])
            if clock is not None:
                clock.now += min(duration, kwargs["timeout"])
            if duration > kwargs["timeout"]:
                raise subprocess.TimeoutExpired(args, kwargs["timeout"])
            return subprocess.CompletedProcess(args, 0)

        runner = Runner({"pkg": "1.0"}, self.root, None, ["python", "test.py"], timeout,
                        deadline=deadline, phase_timeouts=phase_timeouts)
        with patch("depbisect.runner.venv.EnvBuilder.create"), \
                patch("depbisect.runner.subprocess.run", side_effect=run):
            return runner(()), limits

    def test_timeout_is_the_fallback(self):
        self.assertEqual(self.probe()[1], [10, 10, 10])
        self.assertEqual(self.probe(install=600)[1], [600, 10, 10])
        self.assertEqual(self.probe(dependency_check=3)[1], [10, 3, 10])
        self.assertEqual(self.probe(test=2.5)[1], [10, 10, 2.5])
        self.assertEqual(self.probe(install=1, dependency_check=2, test=3)[1], [1, 2, 3])

    def test_a_phase_over_its_own_limit_is_unknown(self):
        for index, phase in enumerate(PHASES):
            with self.subTest(phase):
                durations = [0, 0, 0]
                durations[index] = 5
                result, limits = self.probe(durations=durations, **{phase: 4})
                self.assertEqual(result[0], Outcome.UNKNOWN)
                self.assertEqual((result.phase, result.reason_code), (phase, "timeout"))
                self.assertEqual(len(limits), index + 1)
                # The same phase passes with the shared limit of 10 seconds.
                self.assertEqual(self.probe(durations=durations)[0][0], Outcome.PASS)

    def test_the_search_deadline_caps_every_phase(self):
        clock = Clock()
        deadline = SearchDeadline(100, clock=clock)
        result, limits = self.probe(deadline=deadline, clock=clock, durations=(60, 5, 50),
                                    install=80, test=90)
        # 100 seconds in total: 80, then 10 of the 40 left, then the last 35.
        self.assertEqual(limits, [80, 10, 35])
        self.assertEqual((result[0], result.phase, result.reason_code),
                         (Outcome.UNKNOWN, "test", "time_budget_exhausted"))

        clock = Clock()
        result, limits = self.probe(deadline=SearchDeadline(100, clock=clock), clock=clock,
                                    durations=(60, 5, 50), install=80, test=20)
        self.assertEqual(limits, [80, 10, 20])
        self.assertEqual((result[0], result.phase, result.reason_code),
                         (Outcome.UNKNOWN, "test", "timeout"))

    def test_a_phase_timeout_never_establishes_minimality(self):
        changes = (Change("a", "1", "2"), Change("b", "1", "2"))

        def oracle(candidate):
            if len(candidate) == 1:
                return self.probe(durations=(0, 0, 5), test=4)[0]
            return (Outcome.FAIL if candidate else Outcome.PASS), "test"

        result = isolate(changes, oracle)
        self.assertEqual((result.status, result.one_minimal), ("PARTIAL", False))
        self.assertEqual(result.unknown_removals, ("a", "b"))

    def test_runner_rejects_invalid_overrides(self):
        for invalid in (0, -1, float("inf"), float("nan"), True, "2", None):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "test timeout"):
                self.probe(test=invalid)
        with self.assertRaisesRegex(ValueError, "setup"):
            self.probe(setup=5)

    def arguments(self, mode, *options):
        snapshots = [str(self.good)] + ([str(self.bad)] if mode == "bisect" else [])
        return [mode, *snapshots, "--project", str(self.root), "--allow-index", "--execute",
                *options, "--json", "--test", "python"]

    def test_cli_passes_the_overrides_to_the_runner(self):
        cases = {
            (): None,
            ("--install-timeout", "600"): {"install": 600.0},
            ("--install-timeout=1", "--dependency-check-timeout=2", "--test-timeout=3"):
                {"install": 1.0, "dependency_check": 2.0, "test": 3.0},
        }
        for mode in ("probe", "bisect"):
            for options, expected in cases.items():
                with self.subTest(mode, options=options), \
                        patch("depbisect.__main__.Runner") as runner, \
                        contextlib.redirect_stdout(io.StringIO()):
                    runner.return_value.return_value = (Outcome.UNKNOWN, "fake")
                    self.assertEqual(main(self.arguments(mode, *options)), 2)
                    self.assertEqual(runner.call_args.args[4], 120)
                    self.assertEqual(runner.call_args.kwargs.get("phase_timeouts"), expected)

    def test_cli_rejects_invalid_overrides_before_running(self):
        for mode in ("probe", "bisect"):
            for phase in PHASES:
                for value in ("0", "-1", "nan", "inf"):
                    option = f"--{phase.replace('_', '-')}-timeout={value}"
                    output = io.StringIO()
                    with self.subTest(mode, option=option), \
                            patch("depbisect.__main__.Runner") as runner, \
                            contextlib.redirect_stdout(output), \
                            self.assertRaises(SystemExit) as raised:
                        main(self.arguments(mode, option, "--json-errors"))
                    self.assertEqual(raised.exception.code, 2)
                    runner.assert_not_called()
                    error = json.loads(output.getvalue())["error"]
                    self.assertEqual(error["category"], "usage")
                    self.assertIn(phase.replace("_", " ") + " timeout must be a finite number > 0",
                                  error["message"])


if __name__ == "__main__":
    unittest.main()
