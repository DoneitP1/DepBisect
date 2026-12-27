import contextlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from depbisect.core import Outcome
from depbisect.lockfiles import Snapshot, read_snapshot, validate_pair
from depbisect.__main__ import main
from depbisect import lockfiles

FIXTURES = Path(__file__).parent / "fixtures"
GOOD = FIXTURES / "good.uv.lock"
BAD = FIXTURES / "bad.uv.lock"
ROOT = Path(__file__).resolve().parents[1]


class MissingToml(unittest.TestCase):
    def test_python_310_flat_still_supported(self):
        with patch.object(lockfiles, "tomllib", None):
            self.assertEqual(read_snapshot(ROOT / "demo/good.txt").format, "flat")
            with self.assertRaisesRegex(ValueError, "Python 3.11"):
                read_snapshot(GOOD)


@unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
class UvLockTests(unittest.TestCase):
    def parse_mutated(self, text):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "uv.lock"
            path.write_text(text, encoding="utf-8")
            return read_snapshot(path)

    def setUp(self):
        self.good_text = GOOD.read_text(encoding="utf-8")

    def test_real_uv_fixture(self):
        with patch.object(lockfiles, "read_pins", side_effect=AssertionError("not flat")):
            good, bad = read_snapshot(GOOD), read_snapshot(BAD)
        self.assertEqual(good.pins, {"certifi": "2025.8.3", "idna": "3.10"})
        self.assertEqual(bad.pins, {"certifi": "2025.8.3", "idna": "3.11"})
        self.assertEqual(good.root_project, "depbisect-lock-example")
        self.assertEqual(good.format, "uv")
        validate_pair(good, bad)

    def test_reject_unsafe_or_ambiguous_lock(self):
        cases = [
            ("version = 1", "version = 2", "unsupported uv lock version"),
            ("revision = 5", "revision = 100", "unsupported uv lock revision"),
            ('requires-python = ">=3.11"', 'requires-python = "^3.11"', "requires-python"),
            ('requires-python = ">=3.11"', 'requires-python = ">=3.11"\nresolution-markers = ["sys_platform == \'win32\'"]', "unsupported fields"),
            ('{ name = "idna" }', '{ name = "idna", marker = "sys_platform == \'linux\'" }', "unsupported fields"),
            ('{ name = "idna" }', '{ name = "idna", extra = ["foo"] }', "unsupported fields"),
            ('source = { registry = "https://pypi.org/simple" }', 'source = { git = "https://example.invalid/pkg" }', "public PyPI"),
            ('source = { virtual = "." }', 'source = { editable = "." }', "public PyPI"),
            ("-py3-none-any.whl", "-cp312-cp312-linux_x86_64.whl", "non-universal"),
            ("sha256:", "md5:", "invalid wheel hash"),
            ('{ name = "certifi" },', '{ name = "missing" },', "closure is incomplete"),
            ('{ name = "certifi" },', "", "outside the virtual root"),
            ('name = "idna"\nversion', 'name = "certifi"\nversion', "multiple entries"),
            ('version = 1', 'version = 1\n[options]\nexclude-newer = "2026-12-27"', "unsupported fields"),
        ]
        for old, new, message in cases:
            with self.subTest(message=message, replacement=new):
                self.assertIn(old, self.good_text)
                with self.assertRaisesRegex(ValueError, message):
                    self.parse_mutated(self.good_text.replace(old, new, 2 if old == "sha256:" else 1))

    def test_invalid_toml_fails_closed(self):
        with self.assertRaisesRegex(ValueError, "invalid uv TOML"):
            self.parse_mutated(self.good_text + "\n[broken")

    def test_different_roots_and_ranges_rejected(self):
        original = read_snapshot(GOOD)
        other_root = self.parse_mutated(self.good_text.replace("depbisect-lock-example", "another-project", 1))
        other_range = self.parse_mutated(self.good_text.replace(">=3.11", ">=3.12", 1))
        with self.assertRaisesRegex(ValueError, "different virtual project roots"):
            validate_pair(original, other_root)
        with self.assertRaisesRegex(ValueError, "different requires-python"):
            validate_pair(original, other_range)
        with self.assertRaisesRegex(ValueError, "mixed snapshot"):
            validate_pair(original, Snapshot(original.pins, "flat"), executing=True)

    def test_current_python_range_is_checked_before_execution(self):
        too_new = self.parse_mutated(self.good_text.replace(">=3.11", ">=99.0", 1))
        with self.assertRaisesRegex(ValueError, "does not satisfy uv lock"):
            validate_pair(too_new, too_new, executing=True)

    def test_cli_diff_real_fixture(self):
        result = subprocess.run(
            [sys.executable, "-m", "depbisect", "diff", str(GOOD), str(BAD), "--json"],
            cwd=ROOT, check=True, capture_output=True, text=True
        )
        self.assertEqual(json.loads(result.stdout), [{"name": "idna", "before": "3.10", "after": "3.11"}])

    def test_cli_reports_lock_provenance_and_unknown(self):
        def probe(changes):
            return (Outcome.UNKNOWN if changes else Outcome.PASS, "missing wheel" if changes else "test exit 0")
        output = io.StringIO()
        with tempfile.TemporaryDirectory() as wheelhouse, patch(
            "depbisect.__main__.Runner", return_value=probe
        ), contextlib.redirect_stdout(output):
            code = main([
                "bisect", str(GOOD), str(BAD), "--project", str(ROOT / "demo/project"),
                "--wheelhouse", wheelhouse, "--execute", "--test", "python", "test_regression.py", "--json"
            ])
        self.assertEqual(code, 2)
        report = json.loads(output.getvalue())
        self.assertEqual(report["status"], "REGRESSION_NOT_REPRODUCED")
        self.assertEqual(report["summary"]["outcomes"], {"PASS": 1, "FAIL": 0, "UNKNOWN": 1})
        self.assertEqual(report["summary"]["unknown_reasons"], {"missing wheel": 1})
        self.assertEqual(report["inputs"]["good_snapshot"]["format"], "uv")
        self.assertEqual(len(report["inputs"]["good_sha256"]), 64)
        self.assertIn("Verify", report["next_step"])
        self.assertIn("not uv sync", report["reproducibility_note"])


    def test_uv_distribution_name_validation_and_duplicates(self):
        valid_wheel = (
            'url = "https://files.pythonhosted.org/packages/ab/cd/demo_pkg-1.0-py3-none-any.whl", '
            'hash = "sha256:' + "a" * 64 + '", size = 100'
        )
        valid_lock = f"""
version = 1
revision = 2
requires-python = ">=3.11"

[[package]]
name = "root_app.1"
version = "0.1.0"
source = {{ virtual = "." }}
dependencies = [{{ name = "Foo_bar.baz-2" }}]
metadata = {{ requires-dist = [{{ name = "Foo_bar.baz-2", specifier = ">=1.0" }}] }}

[[package]]
name = "Foo_bar.baz-2"
version = "1.0.0"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{{ {valid_wheel} }}]
"""
        snap = self.parse_mutated(valid_lock)
        self.assertEqual(snap.root_project, "root-app-1")
        self.assertEqual(snap.pins, {"foo-bar-baz-2": "1.0.0"})

        # Invalid trailing separator in package name, root name, dependency name, and requires-dist name
        for mutated in (
            valid_lock.replace('name = "root_app.1"', 'name = "root-"'),
            valid_lock.replace('name = "Foo_bar.baz-2"', 'name = "demo-"'),
            valid_lock.replace('dependencies = [{ name = "Foo_bar.baz-2" }]', 'dependencies = [{ name = "dep." }]'),
            valid_lock.replace('requires-dist = [{ name = "Foo_bar.baz-2"', 'requires-dist = [{ name = "req_"'),
        ):
            with self.assertRaises(ValueError):
                self.parse_mutated(mutated)

        # Duplicate normalized package names and duplicate normalized dependency names
        dup_pkg = valid_lock + f"""
[[package]]
name = "foo-bar-baz-2"
version = "2.0.0"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{{ {valid_wheel} }}]
"""
        with self.assertRaisesRegex(ValueError, "multiple entries"):
            self.parse_mutated(dup_pkg)

        dup_dep = valid_lock.replace(
            'dependencies = [{ name = "Foo_bar.baz-2" }]',
            'dependencies = [{ name = "Foo_bar.baz-2" }, { name = "foo-bar-baz-2" }]',
        )
        with self.assertRaisesRegex(ValueError, "duplicate dependencies"):
            self.parse_mutated(dup_dep)


    def test_uv_virtual_root_requires_dist_matches_dependencies(self):
        valid_wheel = (
            'url = "https://files.pythonhosted.org/packages/ab/cd/demo_pkg-1.0-py3-none-any.whl", '
            'hash = "sha256:' + "b" * 64 + '", size = 100'
        )
        base_lock = f"""
version = 1
revision = 2
requires-python = ">=3.11"

[[package]]
name = "root-app"
version = "0.1.0"
source = {{ virtual = "." }}
dependencies = [{{ name = "Foo_Bar" }}]
__META__

[[package]]
name = "foo-bar"
version = "1.0.0"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{{ {valid_wheel} }}]
"""
        # Matching normalized name passes
        matching = base_lock.replace(
            "__META__",
            'metadata = { requires-dist = [{ name = "foo.bar", specifier = ">=1.0" }] }',
        )
        self.assertEqual(self.parse_mutated(matching).pins, {"foo-bar": "1.0.0"})

        # Absent metadata still passes
        no_meta = base_lock.replace("__META__", "")
        self.assertEqual(self.parse_mutated(no_meta).pins, {"foo-bar": "1.0.0"})

        # Extra / mismatched requirement in root metadata is rejected
        extra_req = base_lock.replace(
            "__META__",
            'metadata = { requires-dist = [{ name = "foo-bar" }, { name = "other-pkg" }] }',
        )
        with self.assertRaisesRegex(ValueError, "requires-dist"):
            self.parse_mutated(extra_req)

        # Missing dependency in root metadata.requires-dist is rejected
        empty_req = base_lock.replace(
            "__META__",
            "metadata = { requires-dist = [] }",
        )
        with self.assertRaisesRegex(ValueError, "requires-dist"):
            self.parse_mutated(empty_req)

        # Duplicate normalized names in requires-dist are rejected
        dup_req = base_lock.replace(
            "__META__",
            'metadata = { requires-dist = [{ name = "Foo_Bar" }, { name = "foo-bar" }] }',
        )
        with self.assertRaisesRegex(ValueError, "duplicate"):
            self.parse_mutated(dup_req)


if __name__ == "__main__":
    unittest.main()
