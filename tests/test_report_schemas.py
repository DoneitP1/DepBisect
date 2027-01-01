"""Schema compatibility tests; jsonschema is optional, not a runtime requirement."""
import contextlib
import copy
import io
import json
from importlib.resources import files
from pathlib import Path
import tempfile
import unittest

from depbisect import lockfiles
from depbisect.__main__ import main
from test_versioned_reports import CASES, request
from test_detailed_diff import lock

try:
    from jsonschema import Draft202012Validator, ValidationError
except ImportError:
    Draft202012Validator = None

FIXTURES = Path(__file__).parent / "fixtures" / "reports"
MODES = ("diff", "probe", "bisect")


def schema(mode):
    return json.loads(files("depbisect").joinpath("schemas", f"{mode}-v1.schema.json").read_text(encoding="utf-8"))


class SchemaResources(unittest.TestCase):
    def test_schema_documents_are_available_as_package_resources(self):
        for mode in MODES:
            with self.subTest(mode=mode):
                document = schema(mode)
                self.assertEqual(document["$schema"], "https://json-schema.org/draft/2020-12/schema")
                self.assertEqual(document["properties"]["mode"]["const"], mode)


@unittest.skipUnless(Draft202012Validator, "optional jsonschema validator not installed")
class ReportSchemas(unittest.TestCase):
    def validator(self, mode):
        document = schema(mode)
        Draft202012Validator.check_schema(document)
        return Draft202012Validator(document)

    def test_representative_fixtures_and_current_reports(self):
        for case, (mode, *_rest) in CASES.items():
            with self.subTest(case=case):
                validator = self.validator(mode)
                fixture = json.loads((FIXTURES / f"{case}.json").read_bytes())
                validator.validate(fixture)
                _, observed, _, _ = request(case, versioned=True)
                validator.validate(observed)

    def test_reject_invalid_envelopes_and_report_fields(self):
        for mode, case in (("diff", "diff"), ("probe", "probe-pass"), ("bisect", "bisect-found")):
            validator = self.validator(mode)
            valid = json.loads((FIXTURES / f"{case}.json").read_bytes())
            for key in ("schema_version", "mode", "report"):
                malformed = dict(valid)
                del malformed[key]
                with self.subTest(mode=mode, missing=key), self.assertRaises(ValidationError):
                    validator.validate(malformed)
            for malformed in (
                dict(valid, schema_version=2), dict(valid, schema_version=True),
                dict(valid, schema_version="1"), dict(valid, mode="invalid"),
                dict(valid, report={} if mode == "diff" else []),
                {"error": {"message": "invalid"}},
            ):
                with self.subTest(mode=mode, malformed=malformed), self.assertRaises(ValidationError):
                    validator.validate(malformed)
            bad_field = copy.deepcopy(valid)
            if mode == "diff":
                del bad_field["report"][0]["before"]
            elif mode == "probe":
                bad_field["report"]["duration_seconds"] = "0"
            else:
                del bad_field["report"]["trials"][0]["outcome"]
            with self.subTest(mode=mode, bad_field=bad_field), self.assertRaises(ValidationError):
                validator.validate(bad_field)

    def test_forward_compatible_additions(self):
        for mode, case in (("diff", "diff"), ("probe", "probe-fail"), ("bisect", "bisect-partial")):
            valid = json.loads((FIXTURES / f"{case}.json").read_bytes())
            valid["future_envelope_field"] = {"arbitrary": True}
            if mode == "diff":
                valid["report"][0]["future_change_field"] = "extra"
            else:
                valid["report"]["future_payload_field"] = ["extra"]
                valid["report"]["runtime"]["future_runtime_field"] = 1
                if mode == "bisect":
                    valid["report"]["trials"][0]["future_trial_field"] = None
            with self.subTest(mode=mode):
                self.validator(mode).validate(valid)

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_uv_diff_variants_and_empty_list(self):
        root = FIXTURES.parent
        good, bad = root / "good.uv.lock", root / "bad.uv.lock"
        for left, right in ((good, bad), (good, good)):
            for options in ((), ("--detailed",), ("--edges",)):
                with self.subTest(left=left, right=right, options=options):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(main(["diff", str(left), str(right), "--json",
                                               "--report-version", "1", *options]), 0)
                    payload = json.loads(output.getvalue())
                    self.assertIsInstance(payload["report"], list)
                    self.validator("diff").validate(payload)

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_nonempty_edge_report(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            good, bad = root / "good.lock", root / "bad.lock"
            good.write_text(lock(["p"], [("p", "1", ["child"]), ("child", "1", [])]), encoding="utf-8")
            bad.write_text(lock(["p", "child"], [("p", "1", []), ("child", "1", [])]), encoding="utf-8")
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                self.assertEqual(main(["diff", str(good), str(bad), "--edges", "--json",
                                       "--report-version", "1"]), 0)
            report = json.loads(output.getvalue())
            self.assertEqual(len(report["report"]), 2)
            validator = self.validator("diff")
            validator.validate(report)
            report["report"][0]["change"] = "unknown"
            with self.assertRaises(ValidationError):
                validator.validate(report)
