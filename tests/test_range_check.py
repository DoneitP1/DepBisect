import contextlib
import hashlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from depbisect import lockfiles
from depbisect.__main__ import main

UV_LOCK = Path(__file__).parent / "fixtures" / "good.uv.lock"

try:
    import packaging.specifiers  # noqa: F401
except ImportError:
    packaging = None


class CheckRange(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        # A static check never installs, resolves or runs anything.
        for target in ("depbisect.__main__.Runner", "subprocess.run", "subprocess.Popen",
                       "socket.socket", "venv.EnvBuilder"):
            patcher = patch(target, side_effect=AssertionError(f"check-range used {target}"))
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, content):
        path = self.root / name
        path.write_bytes(content.encode())
        return path

    def run_main(self, *args):
        """Return the exit code, stdout and stderr without raising SystemExit."""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(list(args))
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def check(self, *args, expected=0):
        code, out, err = self.run_main(*args)
        self.assertEqual(code, expected, err)
        return out

    def invalid(self, *args):
        code, out, err = self.run_main(*args)
        self.assertEqual(code, 2)
        return err

    def test_flat_snapshot_statuses_and_report(self):
        path = self.write("pins.txt", "# comment\nFoo_Bar==1.2\nbaz==2.0\n")
        self.assertEqual(self.check("check-range", str(path), "--require", "foo-bar>=1.0,<2"), (
            "Status: SATISFIED | snapshot: flat | checks: 1\n"
            "foo-bar<2,>=1.0: IN_RANGE foo-bar==1.2\n"
        ))
        report = json.loads(self.check(
            "check-range", str(path), "--require", "foo-bar>=1.0,<2",
            "--require", "baz<2", "--require", "missing>=1", "--json", expected=1))
        self.assertEqual(report["status"], "UNSATISFIED")
        self.assertEqual(report["snapshot_sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(report["snapshot"]["format"], "flat")
        self.assertEqual(report["snapshot"]["packages"], 2)
        self.assertEqual(report["checked"], [
            {"requirement": "foo-bar>=1.0,<2", "name": "foo-bar", "specifier": "<2,>=1.0",
             "version": "1.2", "status": "IN_RANGE"},
            {"requirement": "baz<2", "name": "baz", "specifier": "<2",
             "version": "2.0", "status": "OUT_OF_RANGE"},
            {"requirement": "missing>=1", "name": "missing", "specifier": ">=1",
             "version": None, "status": "ABSENT"},
        ])

    def test_absent_pins_and_out_of_range_fail_the_check(self):
        path = self.write("pins.txt", "baz==2.0\n")
        for requirement, status in (("baz>=1", "IN_RANGE"), ("baz<2", "OUT_OF_RANGE"),
                                    ("nosuch>=1", "ABSENT")):
            with self.subTest(requirement=requirement):
                report = json.loads(self.check(
                    "check-range", str(path), "--require", requirement, "--json",
                    expected=0 if status == "IN_RANGE" else 1))
                self.assertEqual([c["status"] for c in report["checked"]], [status])
        self.assertIn("nosuch>=1: ABSENT (absent)\n",
                      self.check("check-range", str(path), "--require", "nosuch>=1", expected=1))
        self.assertIn("baz<2: OUT_OF_RANGE baz==2.0\n",
                      self.check("check-range", str(path), "--require", "baz<2", expected=1))

    def test_normalized_names_match_snapshot_pins(self):
        path = self.write("pins.txt", "foo-bar==1.2\n")
        for requirement in ("Foo_Bar", "foo.bar", "FOO--BAR", "foo_bar"):
            with self.subTest(requirement=requirement):
                report = json.loads(self.check(
                    "check-range", str(path), "--require", f"{requirement}>=1,<2", "--json"))
                self.assertEqual(report["checked"][0]["name"], "foo-bar")
                self.assertEqual(report["checked"][0]["status"], "IN_RANGE")

    def test_prerelease_pins_are_compared_as_versions(self):
        path = self.write("pins.txt", "pre==2.0rc1\n")
        for requirement, status in (
            ("pre==2.0rc1", "IN_RANGE"),
            ("pre>=2.0rc1", "IN_RANGE"),
            ("pre<3", "IN_RANGE"),
            ("pre>=1.0,<3", "IN_RANGE"),
            ("pre>=2.0", "OUT_OF_RANGE"),
            # PEP 440 excludes prereleases of the version an exclusive bound names.
            ("pre<2", "OUT_OF_RANGE"),
            ("pre<2.0", "OUT_OF_RANGE"),
            ("pre<2.0rc1", "OUT_OF_RANGE"),
        ):
            with self.subTest(requirement=requirement):
                report = json.loads(self.check(
                    "check-range", str(path), "--require", requirement, "--json",
                    expected=0 if status == "IN_RANGE" else 1))
                self.assertEqual(report["checked"][0]["version"], "2.0rc1")
                self.assertEqual(report["checked"][0]["status"], status)

    @unittest.skipIf(lockfiles.tomllib is None, "uv.lock parsing requires Python 3.11+")
    def test_uv_snapshot_uses_projected_pins(self):
        report = json.loads(self.check(
            "check-range", str(UV_LOCK), "--require", "certifi>=2025.8",
            "--require", "idna<3.9", "--require", "depbisect-lock-example>=0",
            "--json", expected=1))
        self.assertEqual(report["status"], "UNSATISFIED")
        self.assertEqual(report["snapshot"]["format"], "uv")
        self.assertEqual([(c["name"], c["version"], c["status"]) for c in report["checked"]], [
            ("certifi", "2025.8.3", "IN_RANGE"),
            # 3.10 sorts above 3.9 under PEP 440 ordering, whatever the string order.
            ("idna", "3.10", "OUT_OF_RANGE"),
            # The virtual project root is not a pinned dependency of itself.
            ("depbisect-lock-example", None, "ABSENT"),
        ])
        self.assertEqual(self.check("check-range", str(UV_LOCK), "--require", "IDNA>=3.10"), (
            "Status: SATISFIED | snapshot: uv | checks: 1\n"
            "idna>=3.10: IN_RANGE idna==3.10\n"
        ))

    @unittest.skipIf(lockfiles.tomllib is None, "uv.lock parsing requires Python 3.11+")
    def test_explicit_format_and_stdin(self):
        pins = self.write("pins.lock", "idna==3.10\n")
        self.assertIn("snapshot: flat", self.check(
            "check-range", str(pins), "--require", "idna>=3", "--input-format", "flat"))
        self.assertIn("invalid uv TOML", self.invalid(
            "check-range", str(pins), "--require", "idna>=3"))
        lock = self.write("uv.txt", UV_LOCK.read_text(encoding="utf-8"))
        self.assertIn("snapshot: uv", self.check(
            "check-range", str(lock), "--require", "idna>=3", "--input-format", "uv"))
        with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(b"idna==3.10\n"), encoding="utf-8")):
            self.assertIn("idna>=3: IN_RANGE", self.check(
                "check-range", "-", "--require", "idna>=3", "--input-format", "flat"))
            self.assertIn("stdin snapshots need an explicit",
                          self.invalid("check-range", "-", "--require", "idna>=3"))

    def test_invalid_specifiers_and_requirements_are_usage_errors(self):
        path = self.write("pins.txt", "foo==1.0\n")
        for requirement, message in (
            ("foo>=", "invalid version specifier"),
            ("foo~=1", "invalid version specifier"),
            ("foo>=1; python_version < '3'", "invalid version specifier"),
            ("foo @ https://example.com/foo-1.0-py3-none-any.whl", "invalid version specifier"),
            ("foo bar>=1", "invalid version specifier"),
            ("foo", "has no version specifier"),
            ("", "expected a package name"),
            (">=1.0", "expected a package name"),
        ):
            with self.subTest(requirement=requirement):
                code, out, err = self.run_main(
                    "check-range", str(path), "--require", requirement)
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn(message, err)

    def test_usage_errors_are_reported_as_json_when_requested(self):
        path = self.write("pins.txt", "foo==1.0\n")
        code, out, err = self.run_main(
            "check-range", str(path), "--require", "foo>=>=", "--json-errors")
        self.assertEqual((code, err), (2, ""))
        error = json.loads(out)["error"]
        self.assertEqual(error["category"], "usage")
        self.assertEqual(error["exit_code"], 2)
        self.assertIn("invalid version specifier", error["message"])

    def test_duplicate_and_missing_requirements(self):
        path = self.write("pins.txt", "foo==1.0\n")
        self.assertIn("duplicate requirement for package foo", self.invalid(
            "check-range", str(path), "--require", "foo>=1", "--require", "FOO<2"))
        self.assertIn("--require", self.invalid("check-range", str(path)))
        self.assertIn("unexpected test arguments", self.invalid(
            "check-range", str(path), "--require", "foo>=1", "--", "-q"))

    @unittest.skipUnless(packaging, "check-range needs the pep440 extra")
    def test_packaging_is_only_needed_when_requested(self):
        path = self.write("pins.txt", "foo==1.0\n")
        with patch.dict(sys.modules, {"packaging.specifiers": None, "packaging.version": None}):
            self.assertIn("install depbisect-cli[pep440]", self.invalid(
                "check-range", str(path), "--require", "foo>=1"))
            # validate stays usable without the optional dependency.
            self.assertIn("Status: VALID", self.check("validate", str(path)))


if __name__ == "__main__":
    unittest.main()
