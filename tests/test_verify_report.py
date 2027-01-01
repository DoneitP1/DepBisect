import contextlib
import hashlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome

GOOD = b"demo==1\n"
BAD = b"demo==2\n"


def run(*args):
    output, error = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(output), contextlib.redirect_stderr(error):
        try:
            code = main([str(arg) for arg in args])
        except SystemExit as exc:
            code = exc.code
    return code, output.getvalue(), error.getvalue()


class VerifyReportTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.good = self.root / "good.txt"
        self.bad = self.root / "bad.txt"
        self.good.write_bytes(GOOD)
        self.bad.write_bytes(BAD)
        self.path = self.root / "report.json"
        self.path.write_text(self.saved(), encoding="utf-8")

    def saved(self, *options):
        with patch("depbisect.__main__.Runner") as runner:
            runner.return_value.side_effect = [
                (Outcome.PASS, "test exit 0"), (Outcome.FAIL, "test exit 1")]
            code, output, error = run(
                "bisect", self.good, self.bad, "--project", self.root, "--wheelhouse", self.root,
                "--execute", "--json", *options, "--test", "python")
        self.assertEqual((code, error), (0, ""))
        return output

    def verify(self, good=None, bad=None, *options):
        return run("verify-report", self.path, good or self.good, bad or self.bad, *options)

    def verify_json(self, good=None, bad=None):
        code, output, _ = self.verify(good, bad, "--json")
        return code, json.loads(output)

    def test_match_for_plain_and_versioned_reports(self):
        for options in ((), ("--report-version", "1")):
            with self.subTest(options):
                self.path.write_text(self.saved(*options), encoding="utf-8")
                self.assertEqual(self.verify(), (0, "good: MATCH\nbad: MATCH\n", ""))
                code, report = self.verify_json()
                self.assertEqual((code, report["status"]), (0, "MATCH"))
                self.assertEqual(report["inputs"]["good"], {
                    "match": True,
                    "recorded_sha256": hashlib.sha256(GOOD).hexdigest(),
                    "actual_sha256": hashlib.sha256(GOOD).hexdigest(),
                    "matches_other_input": False,
                })

    def test_changed_byte_is_a_mismatch_even_with_the_same_pins(self):
        self.bad.write_bytes(BAD.replace(b"\n", b"\r\n"))
        code, output, _ = self.verify()
        self.assertEqual(code, 1)
        self.assertIn("good: MATCH\nbad: MISMATCH\n", output)
        self.assertIn("It doesn't show whether the pins differ.", output)
        self.assertNotIn("This file matches", output)
        code, report = self.verify_json()
        self.assertEqual((code, report["status"]), (1, "MISMATCH"))
        self.assertTrue(report["inputs"]["good"]["match"])
        self.assertFalse(report["inputs"]["bad"]["match"])
        self.assertFalse(report["inputs"]["bad"]["matches_other_input"])

    def test_swapped_inputs_are_identified(self):
        code, output, _ = self.verify(self.bad, self.good)
        self.assertEqual(code, 1)
        self.assertIn("This file matches the recorded bad hash.", output)
        self.assertIn("This file matches the recorded good hash.", output)
        code, report = self.verify_json(self.bad, self.good)
        self.assertEqual(code, 1)
        for entry in report["inputs"].values():
            self.assertFalse(entry["match"])
            self.assertTrue(entry["matches_other_input"])

    def test_files_are_compared_as_bytes_and_never_changed(self):
        self.good.write_bytes(b"\xff not a snapshot")
        before = self.path.read_bytes()
        with patch("depbisect.__main__.Runner") as runner:
            code, report = self.verify_json()
            runner.assert_not_called()
        self.assertEqual(code, 1)
        self.assertFalse(report["inputs"]["good"]["match"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.good.read_bytes(), b"\xff not a snapshot")

    def test_malformed_metadata_exits_two(self):
        report = json.loads(self.path.read_text(encoding="utf-8"))
        inputs = report["inputs"]
        digest = inputs["good_sha256"]
        documents = ["{invalid", "[]", "null", "{}", json.dumps({**report, "inputs": []})]
        documents.append(json.dumps(
            {**report, "inputs": {k: v for k, v in inputs.items() if k != "bad_sha256"}}))
        for value in (None, 1, "", digest[:-1], digest + "0", digest + "\n",
                      digest[:-1] + "g", digest.upper()):
            documents.append(json.dumps({**report, "inputs": {**inputs, "good_sha256": value}}))
        documents.append(json.dumps({"schema_version": 1, "mode": "probe", "report": report}))
        for document in documents:
            with self.subTest(document=document):
                self.path.write_text(document, encoding="utf-8")
                code, output, error = self.verify()
                self.assertEqual((code, output), (2, ""))
                self.assertIn("invalid bisect report", error)

    def test_missing_files_and_extra_arguments_exit_two(self):
        missing = self.root / "missing.txt"
        self.assertEqual(self.verify(missing)[:2], (2, ""))
        self.assertEqual(self.verify(None, missing)[:2], (2, ""))
        self.assertEqual(self.verify(None, None, "--", "extra")[:2], (2, ""))
        self.path.unlink()
        self.assertEqual(self.verify()[:2], (2, ""))


if __name__ == "__main__":
    unittest.main()
