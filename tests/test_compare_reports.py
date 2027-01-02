import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome

GOOD = b"alpha==1\nbeta==1\n"
BAD = b"alpha==2\nbeta==1\n"
RESULTS = {
    "PASS": (Outcome.PASS, "test exit 0"),
    "FAIL": (Outcome.FAIL, "test exit 1"),
    "UNKNOWN": (Outcome.UNKNOWN, "test exit 2"),
}


def run(*args):
    output, error = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
        try:
            code = main([str(arg) for arg in args])
        except SystemExit as exc:
            code = exc.code
    return code, output.getvalue(), error.getvalue()


class CompareReportsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.good = self.root / "good.txt"
        self.bad = self.root / "bad.txt"
        self.good.write_bytes(GOOD)
        self.bad.write_bytes(BAD)
        self.left = self.root / "left.json"
        self.right = self.root / "right.json"

    def saved(self, target, *outcomes, options=()):
        """Save a real bisect report produced without running any subprocess."""
        with patch("depbisect.__main__.Runner") as runner:
            runner.return_value.side_effect = [RESULTS[name] for name in outcomes]
            code, output, error = run(
                "bisect", self.good, self.bad, "--project", self.root, "--wheelhouse",
                self.root, "--execute", "--json", *options, "--test", "python")
        self.assertEqual(error, "")
        self.assertIn(code, (0, 2))
        document = json.loads(output)
        target.write_text(json.dumps(document), encoding="utf-8")
        return document

    def write(self, target, document):
        target.write_text(json.dumps(document), encoding="utf-8")

    def compare(self, *options):
        return run("compare-reports", self.left, self.right, *options)

    def compare_json(self):
        code, output, error = self.compare("--json")
        self.assertEqual(error, "")
        return code, json.loads(output)

    def payload(self, document):
        """Return the legacy payload whether or not the file is versioned."""
        return document["report"] if "schema_version" in document else document

    def test_identical_reports_match_in_both_formats(self):
        legacy = self.saved(self.left, "PASS", "FAIL")
        versioned = self.saved(self.right, "PASS", "FAIL", options=("--report-version", "1"))
        self.assertEqual(versioned["mode"], "bisect")
        for first, second in ((legacy, versioned), (legacy, legacy), (versioned, versioned)):
            self.write(self.left, first)
            self.write(self.right, second)
            code, output, error = self.compare()
            self.assertEqual((code, error), (0, ""))
            self.assertIn("Inputs: same recorded snapshot hashes", output)
            self.assertIn("(match)", output)
            self.assertNotIn("differs", output)
            self.assertIn("The reports record the same status", output)
            code, report = self.compare_json()
            self.assertEqual((code, report["status"]), (0, "MATCH"))
            self.assertNotIn("warning", report)
            self.assertTrue(all(field["match"] for field in report["fields"].values()))
            self.assertEqual(report["fields"]["attempts"]["left"], 2)
            self.assertEqual(report["fields"]["candidate_changes"]["left"],
                             [{"name": "alpha", "before": "1", "after": "2"}])

    def test_different_status_and_candidates_are_reported(self):
        document = self.payload(self.saved(self.left, "PASS", "FAIL"))
        self.write(self.left, document)
        changed = json.loads(json.dumps(document))
        changed["status"] = "PARTIAL"
        self.write(self.right, changed)
        code, output, _ = self.compare()
        self.assertEqual(code, 1)
        self.assertIn("Status: FOUND -> PARTIAL (differs)", output)
        self.assertIn("The reports are not equivalent", output)
        code, report = self.compare_json()
        self.assertEqual((code, report["status"]), (1, "MISMATCH"))
        self.assertEqual(report["fields"]["status"], {
            "match": False, "left": "FOUND", "right": "PARTIAL"})
        self.assertTrue(report["fields"]["inputs"]["match"])

        changed = json.loads(json.dumps(document))
        changed["changes"] = [{"name": "beta", "before": "1", "after": "2"}]
        self.write(self.right, changed)
        code, output, _ = self.compare()
        self.assertEqual(code, 1)
        self.assertIn("Candidate changes: 1 -> 1 (differs)", output)
        self.assertIn("left: alpha 1 -> 2", output)
        self.assertIn("right: beta 1 -> 2", output)
        code, report = self.compare_json()
        self.assertEqual(report["fields"]["candidate_changes"]["right"],
                         [{"name": "beta", "before": "1", "after": "2"}])

    def test_attempt_counts_and_outcomes_are_compared(self):
        self.write(self.left, self.saved(self.left, "PASS", "FAIL"))
        self.write(self.right, self.saved(
            self.right, "PASS", "PASS", "FAIL", "FAIL", options=("--repeats", "2")))
        code, output, _ = self.compare()
        self.assertEqual(code, 1)
        self.assertIn("Attempts: 2 -> 4 (differs)", output)
        self.assertIn("Outcomes: PASS=1, FAIL=1, UNKNOWN=0 -> PASS=2, FAIL=2, UNKNOWN=0 "
                      "(differs)", output)
        code, report = self.compare_json()
        self.assertEqual(code, 1)
        self.assertEqual(report["fields"]["attempts"]["left"], 2)
        self.assertEqual(report["fields"]["attempts"]["right"], 4)
        self.assertTrue(report["fields"]["status"]["match"])
        self.assertTrue(report["fields"]["candidate_changes"]["match"])

    def test_different_inputs_warn_instead_of_claiming_equivalence(self):
        document = self.payload(self.saved(self.left, "PASS", "FAIL"))
        self.write(self.left, document)
        changed = json.loads(json.dumps(document))
        changed["inputs"]["bad_sha256"] = "0" * 64
        self.write(self.right, changed)
        code, output, _ = self.compare()
        self.assertEqual(code, 1)
        self.assertIn("Inputs: differs", output)
        self.assertIn(f"bad_sha256: {document['inputs']['bad_sha256']} -> {'0' * 64}", output)
        self.assertIn("do not show equivalent behavior", output)
        self.assertNotIn("The reports record the same status", output)
        code, report = self.compare_json()
        self.assertEqual((code, report["status"]), (1, "MISMATCH"))
        self.assertFalse(report["fields"]["inputs"]["match"])
        self.assertFalse(report["fields"]["inputs"]["swapped"])
        self.assertIn("different snapshot inputs", report["warning"])
        self.assertTrue(report["fields"]["status"]["match"])

    def test_swapped_inputs_are_identified(self):
        document = self.payload(self.saved(self.left, "PASS", "FAIL"))
        self.write(self.left, document)
        changed = json.loads(json.dumps(document))
        changed["inputs"]["good_sha256"], changed["inputs"]["bad_sha256"] = (
            document["inputs"]["bad_sha256"], document["inputs"]["good_sha256"])
        self.write(self.right, changed)
        code, output, _ = self.compare()
        self.assertEqual(code, 1)
        self.assertIn("swapped good/bad order", output)
        code, report = self.compare_json()
        self.assertEqual(code, 1)
        self.assertTrue(report["fields"]["inputs"]["swapped"])
        self.assertIn("warning", report)

    def test_runtime_metadata_is_compared_per_field(self):
        document = self.payload(self.saved(self.left, "PASS", "FAIL"))
        self.write(self.left, document)
        changed = json.loads(json.dumps(document))
        changed["runtime"]["python_version"] = "3.0.0-different"
        changed["runtime"]["index_mode"] = "allow-index"
        self.write(self.right, changed)
        code, output, _ = self.compare()
        self.assertEqual(code, 1)
        self.assertIn("Runtime: differs", output)
        recorded = document["runtime"]["python_version"]
        self.assertIn(f"python_version: {recorded} -> 3.0.0-different", output)
        self.assertIn("index_mode: offline -> allow-index", output)
        code, report = self.compare_json()
        self.assertEqual(code, 1)
        self.assertEqual(report["fields"]["runtime"]["differences"], {
            "python_version": [recorded, "3.0.0-different"],
            "index_mode": ["offline", "allow-index"],
        })
        self.assertTrue(report["fields"]["inputs"]["match"])
        self.assertNotIn("warning", report)

    def test_reports_are_read_without_running_probes_or_changing_files(self):
        self.write(self.left, self.saved(self.left, "PASS", "FAIL"))
        self.write(self.right, self.saved(self.right, "PASS", "FAIL"))
        before = (self.left.read_bytes(), self.right.read_bytes())
        with patch("depbisect.__main__.Runner") as runner:
            code, _, _ = self.compare()
            runner.assert_not_called()
        self.assertEqual(code, 0)
        self.assertEqual((self.left.read_bytes(), self.right.read_bytes()), before)

    def test_malformed_reports_exit_two(self):
        document = self.payload(self.saved(self.left, "PASS", "FAIL"))
        self.write(self.left, document)
        documents = ["{invalid", "[]", "null", "{}", json.dumps({"runtime": {}})]
        document_without_runtime = {k: v for k, v in document.items() if k != "runtime"}
        documents.append(json.dumps(document_without_runtime))
        for envelope in ({"schema_version": 99, "mode": "bisect", "report": document},
                         {"schema_version": True, "mode": "bisect", "report": document},
                         {"schema_version": 1, "mode": "probe", "report": document},
                         {"schema_version": 1, "mode": "bisect", "report": []}):
            documents.append(json.dumps(envelope))
        for change in ({"status": "BOGUS"},
                       {"changes": {}},
                       {"changes": [{"name": "not canonical", "before": "1", "after": "2"}]},
                       {"changes": [{"name": "alpha", "before": "1", "after": "1"}]},
                       {"changes": [{"name": "alpha", "before": "1", "after": "1!!2"}]},
                       {"trials": {}},
                       {"trials": [{"outcome": "MAYBE"}]},
                       {"summary": {"probes": 3, "outcomes": document["summary"]["outcomes"]}},
                       {"summary": {"probes": 2, "outcomes": {"PASS": 1, "FAIL": 0,
                                                              "UNKNOWN": 0}}},
                       {"runtime": []},
                       {"inputs": {}},
                       {"inputs": {**document["inputs"], "good_sha256": "abc"}}):
            documents.append(json.dumps({**document, **change}))
        for value in documents:
            with self.subTest(document=value):
                self.right.write_text(value, encoding="utf-8")
                code, output, error = self.compare()
                self.assertEqual((code, output), (2, ""))
                self.assertIn("invalid bisect report", error)

    def test_missing_files_and_extra_arguments_exit_two(self):
        self.write(self.left, self.saved(self.left, "PASS", "FAIL"))
        self.write(self.right, self.saved(self.right, "PASS", "FAIL"))
        missing = self.root / "missing.json"
        code, output, error = run("compare-reports", self.left, missing)
        self.assertEqual((code, output), (2, ""))
        self.assertIn("cannot read bisect report", error)
        self.assertEqual(run("compare-reports", missing, self.right)[:2], (2, ""))
        self.assertEqual(self.compare("--", "extra")[:2], (2, ""))
        self.left.unlink()
        self.assertEqual(self.compare()[:2], (2, ""))


if __name__ == "__main__":
    unittest.main()
