import io
import json
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome, SearchDeadline
from depbisect.runner import Runner
from depbisect.summary import summarize


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.good, self.bad = self.root / "good", self.root / "bad"
        self.good.write_bytes(b"a==1\nb==1\n")
        self.bad.write_bytes(b"a==2\nb==2\n")
        self.project = self.root / "src"
        (self.project / "sub").mkdir(parents=True)
        self.wheels = self.root / "wheels"
        self.wheels.mkdir()
        self.saved = self.root / "first.jsonl"
        self.ids = ("--project-id", "source-abc", "--oracle-id", "oracle-def")
        self.calls = []

    def run_search(self, *flags, outcomes=None, ids=None, extra=()):
        self.calls.clear()

        def probe(changes):
            self.calls.append(tuple(c.name for c in changes))
            observation = next(outcomes) if outcomes is not None else (
                Outcome.FAIL if len(changes) == 2 else Outcome.PASS
            )
            if observation is KeyboardInterrupt:
                raise KeyboardInterrupt
            return observation, "private reason"

        args = ["bisect", self.good, self.bad, "--project", self.project,
                "--wheelhouse", self.wheels, "--execute", "--json", "--json-errors",
                *(self.ids if ids is None else ids), *flags, "--test", "python", "private.py", *extra]
        out, err = io.StringIO(), io.StringIO()
        with (patch.object(Runner, "__call__", side_effect=probe),
              redirect_stdout(out), redirect_stderr(err)):
            try:
                code = main(list(map(str, args)))
            except SystemExit as exc:
                code = exc.code
        self.stderr = err.getvalue()
        report = json.loads(out.getvalue())
        self.assertEqual(code, 0 if report.get("report", report).get("status") == "FOUND" else 2)
        return report

    def test_resume_after_interrupt_and_chain_without_counting_old_attempts(self):
        with self.assertRaises(KeyboardInterrupt):
            self.run_search("--save-checkpoint", self.saved,
                            outcomes=iter([Outcome.PASS, Outcome.FAIL, KeyboardInterrupt]))
        first = self.saved.read_bytes()
        for private in (str(self.root), "private.py", "private reason", "source-abc", "oracle-def"):
            self.assertNotIn(private.encode(), first)

        more = self.root / "more.jsonl"
        report = self.run_search("--resume", self.saved, "--save-checkpoint", more,
                                 "--progress", "--budget", 2, "--time-budget", 60)
        self.assertEqual(self.calls, [("b",), ("a",)])
        self.assertEqual(self.stderr.count("started"), 2)
        self.assertEqual(report["status"], "FOUND")
        self.assertEqual(report["summary"]["probes"], 2)
        self.assertEqual(len(report["reused_candidates"]), 2)
        self.assertEqual(self.saved.read_bytes(), first)

        pins, saved = self.root / "pins", self.root / "report.json"
        report = self.run_search("--resume", more, "--write-candidate", pins,
                                 "--save-report", saved, "--report-version", 1)["report"]
        self.assertEqual(self.calls, [])
        self.assertEqual(report["trials"], [])
        self.assertEqual(report["summary"]["total_probe_seconds"], 0)
        self.assertEqual(report["status"], "FOUND")
        self.assertIn("Reused 4", summarize(saved))
        self.assertEqual(pins.read_bytes(), self.bad.read_bytes())

    def test_incomplete_mixed_or_unknown_group_is_retried_in_full(self):
        for last in (KeyboardInterrupt, Outcome.UNKNOWN, Outcome.PASS):
            with self.subTest(last=last):
                observations = iter([Outcome.PASS, Outcome.PASS, Outcome.FAIL, last])
                args = ("--repeats", 2, "--save-checkpoint", self.saved)
                if last is KeyboardInterrupt:
                    with self.assertRaises(KeyboardInterrupt):
                        self.run_search(*args, outcomes=observations)
                else:
                    result = self.run_search(*args, outcomes=observations)
                    self.assertEqual(result["boundary_evidence"], "OBSERVED_UNKNOWN")
                result = self.run_search("--resume", self.saved, "--repeats", 2, "--budget", 3)
                self.assertEqual(self.calls, [("a", "b")] * 2)
                self.assertEqual(result["status"], "PARTIAL")
                self.assertEqual(result["summary"]["remaining_budget"], 1)
                self.assertEqual(result["budget_skipped_removals"], ["a", "b"])
                self.saved.unlink()

    def test_changed_inputs_or_effective_configuration_rejected_before_probing(self):
        self.run_search("--save-checkpoint", self.saved)
        for flag in (
            ("--oracle-id", "new-oracle"), ("--project-id", "new-source"),
            ("--timeout", 1), ("--repeats", 2), ("--include", "a"), ("--scan-masked",),
            ("--find-disjoint",), ("--project-subdir", "sub"), ("--allow-index",),
            ("--exclude-dir", "sub"), ("--fail-codes", 2), ("--python", sys.executable),
            ("--wheelhouse", self.root / "src" / "sub"),
        ):
            with self.subTest(flag=flag):
                self.assertIn("error", self.run_search("--resume", self.saved, *flag))
                self.assertEqual(self.calls, [])
        self.assertIn("error", self.run_search("--resume", self.saved, extra=("--", "--changed")))
        self.assertEqual(self.calls, [])
        for source in (self.bad, self.good):
            raw = source.read_bytes()
            source.write_bytes(raw + b"# same pins\n")
            self.assertIn("error", self.run_search("--resume", self.saved))
            self.assertEqual(self.calls, [])
            source.write_bytes(raw)

    def test_requires_explicit_ids_and_distinct_new_destination(self):
        for ids in ((), self.ids[:2], self.ids[2:], ("--project-id", " ", *self.ids[2:])):
            self.assertIn("error", self.run_search("--save-checkpoint", self.saved, ids=ids))
            self.assertFalse(self.saved.exists())
            self.assertEqual(self.calls, [])
        for dest in (self.good, self.wheels / "run", self.project / "run", self.root / "missing" / "file"):
            self.assertIn("error", self.run_search("--save-checkpoint", dest))
            self.assertEqual(self.calls, [])
        for flag in ("--save-report", "--write-candidate"):
            self.assertIn("error", self.run_search("--save-checkpoint", self.saved, flag, self.saved))
            self.assertFalse(self.saved.exists())
            self.assertEqual(self.calls, [])

    def test_rejects_incompatible_or_damaged_records_without_echoing_them(self):
        self.run_search("--save-checkpoint", self.saved)
        raw = self.saved.read_bytes()
        lines = raw.splitlines(keepends=True)
        self.assertEqual(len(lines), 5)
        for data in (b"", b"not-a-header\n", raw[:-2], raw + lines[-1],
                     raw + b"private garbage\n", raw.replace(b'"PASS"', b'"FAIL"', 1),
                     raw.replace(b'"FAIL"', b'"UNKNOWN"', 1)):
            self.saved.write_bytes(data)
            error = self.run_search("--resume", self.saved)["error"]
            self.assertEqual(self.calls, [])
            self.assertNotIn("private", error["message"])

    def test_late_failure_is_not_reused_as_evidence(self):
        now = [0]

        def observations():
            yield Outcome.PASS
            now[0] = 2
            yield Outcome.FAIL

        deadline = SearchDeadline(1, clock=lambda: now[0])
        with patch("depbisect.__main__.SearchDeadline", return_value=deadline):
            first = self.run_search("--save-checkpoint", self.saved, "--time-budget", 1,
                                    outcomes=observations())
        self.assertTrue(first["summary"]["time_budget_exhausted"])
        self.assertEqual(first["trials"][-1]["outcome"], "UNKNOWN")
        pins = self.root / "candidate"
        resumed = self.run_search("--resume", self.saved, "--time-budget", 60, "--write-candidate", pins,
                                  outcomes=iter([Outcome.PASS]))
        self.assertEqual(self.calls, [("a", "b")])
        self.assertEqual(resumed["boundary_evidence"], "OBSERVED_PASS")
        self.assertFalse(pins.exists())

    def test_confirmed_complements_still_available_after_budget_spent_on_unknowns(self):
        self.good.write_bytes(b"".join(f"{name}==1\n".encode() for name in "abcdef"))
        self.bad.write_bytes(self.good.read_bytes().replace(b"==1", b"==2"))
        # The first two complements (def, abc) are unresolved. Removing ab
        # reveals a confirmed failure in cdef, which reduces to f.
        answers = [Outcome.PASS, Outcome.FAIL, Outcome.UNKNOWN, Outcome.UNKNOWN,
                   Outcome.FAIL, Outcome.FAIL, Outcome.FAIL]
        cold = self.run_search("--save-checkpoint", self.saved, outcomes=iter(answers))
        self.assertEqual([c["name"] for c in cold["changes"]], ["f"])
        resumed = self.run_search("--resume", self.saved, "--budget", 2,
                                  outcomes=iter([Outcome.UNKNOWN, Outcome.UNKNOWN]))
        self.assertEqual(self.calls, [("d", "e", "f"), ("a", "b", "c")])
        self.assertEqual(resumed["changes"], cold["changes"])
        self.assertEqual(resumed["status"], "FOUND")

    def test_masked_and_disjoint_searches_can_resume_at_their_boundaries(self):
        for mode, full in (("--scan-masked", Outcome.PASS), ("--find-disjoint", Outcome.FAIL)):
            with self.subTest(mode=mode):
                self.run_search(mode, "--save-checkpoint", self.saved, "--budget", 2,
                                outcomes=iter([Outcome.PASS, full]))
                resumed = self.run_search(mode, "--resume", self.saved, "--budget", 2,
                                          outcomes=iter([Outcome.FAIL, Outcome.FAIL]))
                self.assertEqual(resumed["status"], "FOUND")
                if mode == "--scan-masked":
                    self.assertEqual(self.calls, [("a",)])
                    self.assertEqual(resumed["masked_scan"]["stop_reason"], "FAILURE_FOUND")
                else:
                    self.assertEqual(self.calls, [("b",), ("a",)])
                    self.assertEqual(len(resumed["disjoint_search"]["groups"]), 2)
                self.saved.unlink()

    def test_interpreter_replaced_in_place_invalidates_the_checkpoint(self):
        executable = self.root / "python"
        executable.write_bytes(b"original")
        info = (tuple(sys.version_info[:4]), {"python_version": "3.12"})
        with patch("depbisect.__main__.inspect_python", return_value=info):
            self.run_search("--python", executable, "--save-checkpoint", self.saved)
            executable.write_bytes(b"replaced")
            result = self.run_search("--python", executable, "--resume", self.saved)
        self.assertIn("incompatible checkpoint", result["error"]["message"])
        self.assertEqual(self.calls, [])

    def test_disabled_by_default(self):
        report = self.run_search(ids=())
        self.assertEqual(len(self.calls), 4)
        self.assertNotIn("reused_candidates", report)
        self.assertFalse(self.saved.exists())
