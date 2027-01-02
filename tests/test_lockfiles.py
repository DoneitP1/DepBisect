import contextlib
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from depbisect.core import Outcome
from depbisect.lockfiles import Snapshot, read_snapshot, read_snapshot_with_hash, validate_pair
from depbisect.__main__ import main
from depbisect import lockfiles

FIXTURES = Path(__file__).parent / "fixtures"
GOOD = FIXTURES / "good.uv.lock"
BAD = FIXTURES / "bad.uv.lock"
ROOT = Path(__file__).resolve().parents[1]
CERTIFI_WHEEL_HASH = "f6c12493cfb1b06ba2ff328595af9350c65d6644968e5d3a2ffd78699af217a5"


class SnapshotProvenance(unittest.TestCase):
    def check_report(self, good_bytes, bad_bytes, suffix, input_format=None):
        with tempfile.TemporaryDirectory() as directory:
            good = Path(directory) / ("good" + suffix)
            bad = Path(directory) / ("bad" + suffix)
            good.write_bytes(good_bytes)
            bad.write_bytes(bad_bytes)

            def probe(changes):
                if not changes:
                    good.write_bytes(b"replacement==1\n")
                    bad.write_bytes(b"replacement==2\n")
                    return Outcome.PASS, "baseline"
                return Outcome.FAIL, "regression"

            args = ["bisect", str(good), str(bad), "--project", directory, "--wheelhouse", directory]
            if input_format is not None:
                args.extend(["--input-format", input_format])
            output = io.StringIO()
            with patch("depbisect.__main__.Runner", return_value=probe), contextlib.redirect_stdout(output):
                code = main([*args, "--execute", "--json", "--test", "python"])
        self.assertEqual(code, 0)
        report = json.loads(output.getvalue())
        self.assertEqual(report["changes"], [{"name": "idna", "before": "3.10", "after": "3.11"}])
        self.assertEqual(report["summary"]["probes"], 2)
        self.assertEqual(report["inputs"]["good_sha256"], hashlib.sha256(good_bytes).hexdigest())
        self.assertEqual(report["inputs"]["bad_sha256"], hashlib.sha256(bad_bytes).hexdigest())
        expected_format = input_format or ("uv" if suffix == ".lock" else "flat")
        expected_metadata = {
            "format": expected_format,
            "packages": 2 if expected_format == "uv" else 1,
            "root_project": "depbisect-lock-example" if expected_format == "uv" else None,
            "requires_python": ">=3.11.0" if expected_format == "uv" else None,
        }
        for side in ("good", "bad"):
            self.assertEqual(report["inputs"][f"{side}_snapshot"], expected_metadata)

    def test_flat_report_uses_original_bytes(self):
        self.check_report(b"\xef\xbb\xbfidna==3.10\r\n", b"idna==3.11\n", ".txt")

    def test_explicit_flat_report_uses_original_bytes(self):
        self.check_report(
            b"\xef\xbb\xbfidna==3.10\r\n", b"idna==3.11\n", ".lock", "flat"
        )

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_uv_report_uses_original_bytes(self):
        self.check_report(GOOD.read_bytes(), BAD.read_bytes(), ".lock")

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_explicit_uv_report_uses_original_bytes(self):
        self.check_report(GOOD.read_bytes(), BAD.read_bytes(), ".txt", "uv")


class SnapshotFormats(unittest.TestCase):
    def test_explicit_flat_lock_and_default_auto(self):
        data = b"\xef\xbb\xbfidna==3.10\r\n"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "requirements.lock"
            path.write_bytes(data)
            with self.assertRaises(ValueError):
                read_snapshot(path)
            with self.assertRaises(ValueError):
                read_snapshot(path, input_format="auto")
            expected = Snapshot({"idna": "3.10"}, "flat")
            self.assertEqual(read_snapshot(path, input_format="flat"), expected)
            self.assertEqual(
                read_snapshot_with_hash(path, input_format="flat"),
                (expected, hashlib.sha256(data).hexdigest()),
            )
            path = path.with_suffix(".txt")
            path.write_bytes(data)
            self.assertEqual(read_snapshot(path), expected)
            self.assertEqual(read_snapshot(path, input_format="auto"), expected)
            with self.assertRaisesRegex(ValueError, "input format"):
                read_snapshot(path, input_format="unknown")

    def test_cli_explicit_flat_diff(self):
        with tempfile.TemporaryDirectory() as directory:
            good = Path(directory) / "good.lock"
            bad = Path(directory) / "bad.LOCK"
            good.write_text("idna==3.10\n", encoding="utf-8")
            bad.write_text("idna==3.11\n", encoding="utf-8")
            command = [sys.executable, "-B", "-m", "depbisect", "diff", str(good), str(bad), "--json"]
            auto = subprocess.run(command, cwd=ROOT, capture_output=True, text=True)
            self.assertEqual(auto.returncode, 2)
            result = subprocess.run(
                [*command, "--input-format", "flat"], cwd=ROOT, capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(
                json.loads(result.stdout),
                [{"name": "idna", "before": "3.10", "after": "3.11"}],
            )


class MissingToml(unittest.TestCase):
    def test_python_310_flat_still_supported(self):
        with patch.object(lockfiles, "tomllib", None):
            self.assertEqual(read_snapshot(ROOT / "demo/good.txt").format, "flat")
            with self.assertRaisesRegex(ValueError, "Python 3.11"):
                read_snapshot(GOOD)

    def test_explicit_formats_without_tomllib(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "requirements.lock"
            path.write_text("idna==3.10\n", encoding="utf-8")
            with patch.object(lockfiles, "tomllib", None):
                self.assertEqual(read_snapshot(path, input_format="flat").pins, {"idna": "3.10"})
                with self.assertRaisesRegex(ValueError, "Python 3.11"):
                    read_snapshot(ROOT / "demo/good.txt", input_format="uv")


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

    def test_export_pins_is_static_sorted_and_reproducible(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "snapshot.toml"
            lock.write_text(
                self.good_text.replace('"certifi"', '"Z_pkg"').replace(
                    "certifi-2025.8.3-py3-none-any.whl", "z_pkg-2025.8.3-py3-none-any.whl"
                ),
                encoding="utf-8",
            )
            expected = b"idna==3.10\nz-pkg==2025.8.3\n"
            for name in ("first.txt", "second.txt"):
                target = Path(directory) / name
                output = io.StringIO()
                with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(output):
                    self.assertEqual(main(["export-pins", str(lock), "--output", str(target)]), 0)
                runner.assert_not_called()
                self.assertEqual(target.read_bytes(), expected)
                self.assertIn(hashlib.sha256(expected).hexdigest(), output.getvalue())

    def test_export_pins_validates_before_creating_a_file(self):
        with tempfile.TemporaryDirectory() as directory:
            lock = Path(directory) / "uv.lock"
            target = Path(directory) / "pins.txt"
            cases = [
                ("[broken", "invalid uv TOML"),
                (self.good_text.replace("version = 1", "version = 2", 1), "unsupported uv lock version"),
            ]
            for data, message in cases:
                lock.write_text(data, encoding="utf-8")
                stderr = io.StringIO()
                with self.assertRaises(SystemExit) as error, contextlib.redirect_stderr(stderr):
                    main(["export-pins", str(lock), "-o", str(target)])
                self.assertEqual(error.exception.code, 2)
                self.assertIn(message, stderr.getvalue())
                self.assertFalse(target.exists())

    def test_export_pins_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "pins.txt"
            target.write_bytes(b"keep me")
            stderr = io.StringIO()
            with self.assertRaises(SystemExit) as error, contextlib.redirect_stderr(stderr):
                main(["export-pins", str(GOOD), "-o", str(target)])
            self.assertEqual(error.exception.code, 2)
            # OSError uses repr for the filename, including escaped Windows separators.
            self.assertIn(repr(str(target)), stderr.getvalue())
            self.assertEqual(target.read_bytes(), b"keep me")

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
            ('name = "idna"\nversion = "', 'name = "idna"\nversion = "1!!', "idna is not locked to a valid PEP 440 version"),
            ('version = 1', 'version = 1\n[options]\nexclude-newer = "2026-12-27"', "unsupported fields"),
        ]
        for old, new, message in cases:
            with self.subTest(message=message, replacement=new):
                self.assertIn(old, self.good_text)
                with self.assertRaisesRegex(ValueError, message):
                    self.parse_mutated(self.good_text.replace(old, new, 2 if old == "sha256:" else 1))

    def test_identical_repeated_wheel_records_collapse(self):
        block = self.certifi_wheels_block()
        record = block[len("wheels = [\n"):-len("]\n")]
        repeated = self.good_text.replace(block, "wheels = [\n" + record + record + "]\n", 1)
        snapshot = self.parse_mutated(repeated)
        self.assertEqual(snapshot, read_snapshot(GOOD))
        self.assertEqual(
            snapshot.wheel_hashes["certifi"],
            (("certifi-2025.8.3-py3-none-any.whl", CERTIFI_WHEEL_HASH),),
        )

    def test_conflicting_hashes_for_one_artifact_are_rejected(self):
        block = self.certifi_wheels_block()
        record = block[len("wheels = [\n"):-len("]\n")]
        # Same artifact filename, different digest: the lock authorizes no single artifact.
        conflicting = self.good_text.replace(
            block,
            "wheels = [\n" + record + record.replace("sha256:" + CERTIFI_WHEEL_HASH, "sha256:" + "0" * 64) + "]\n",
            1,
        )
        with self.assertRaisesRegex(ValueError, "conflicting hashes for wheel"):
            self.parse_mutated(conflicting)

    def test_distinct_wheel_alternatives_are_retained(self):
        block = self.certifi_wheels_block()
        record = block[len("wheels = [\n"):-len("]\n")]
        alternative = record.replace(
            "certifi-2025.8.3-py3-none-any.whl", "certifi-2025.8.3-py2.py3-none-any.whl"
        ).replace("sha256:" + CERTIFI_WHEEL_HASH, "sha256:" + "1" * 64)
        both = self.good_text.replace(block, "wheels = [\n" + record + alternative + "]\n", 1)
        snapshot = self.parse_mutated(both)
        self.assertEqual(
            snapshot.wheel_hashes["certifi"],
            (
                ("certifi-2025.8.3-py3-none-any.whl", CERTIFI_WHEEL_HASH),
                ("certifi-2025.8.3-py2.py3-none-any.whl", "1" * 64),
            ),
        )

    def certifi_wheels_block(self):
        start = self.good_text.index("wheels = [", self.good_text.index('name = "certifi"'))
        return self.good_text[start:self.good_text.index("\n]\n", start) + 3]

    def test_virtual_root_metadata_names_agree(self):
        original = read_snapshot(GOOD)
        # Case-normalization and missing metadata remain supported.
        normalized = self.good_text.replace('name = "certifi", specifier', 'name = "CERTIFI", specifier')
        self.assertEqual(self.parse_mutated(normalized), original)
        start = self.good_text.index('[package.metadata]')
        end = self.good_text.index('[[package]]', start)
        self.assertEqual(self.parse_mutated(self.good_text[:start] + self.good_text[end:]), original)
        for replacement in ('name = "different", specifier', 'name = "IDNA", specifier'):
            with self.subTest(replacement=replacement):
                mutated = self.good_text.replace('name = "certifi", specifier', replacement)
                with self.assertRaisesRegex(ValueError, 'virtual root metadata.requires-dist'):
                    self.parse_mutated(mutated)
        empty = self.good_text[:start] + '[package.metadata]\nrequires-dist = []\n\n' + self.good_text[end:]
        with self.assertRaisesRegex(ValueError, 'does not match'):
            self.parse_mutated(empty)

    def test_nonroot_repeated_requirements_remain_supported(self):
        # Synthetic metadata; not a claim that the real fixture certifi has these dependencies.
        offset = self.good_text.index('[[package]]', self.good_text.index('[[package]]') + 1)
        metadata = ('[package.metadata]\nrequires-dist = ['
                    '{name = "idna", specifier = ">=3"}, '
                    '{name = "IDNA", specifier = "<4"}]\n\n')
        self.assertEqual(self.parse_mutated(self.good_text[:offset] + metadata + self.good_text[offset:]),
                         read_snapshot(GOOD))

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

    def test_explicit_uv_on_non_lock_suffix(self):
        with tempfile.TemporaryDirectory() as directory:
            good = Path(directory) / "good.txt"
            bad = Path(directory) / "bad.txt"
            good.write_bytes(GOOD.read_bytes())
            bad.write_bytes(BAD.read_bytes())
            self.assertEqual(read_snapshot(good, input_format="uv"), read_snapshot(GOOD))
            result = subprocess.run(
                [sys.executable, "-B", "-m", "depbisect", "diff", str(good), str(bad),
                 "--input-format", "uv", "--json"],
                cwd=ROOT, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(result.stdout), [{"name": "idna", "before": "3.10", "after": "3.11"}])
            upper = good.with_suffix(".LOCK")
            upper.write_bytes(GOOD.read_bytes())
            self.assertEqual(read_snapshot(upper, input_format="auto"), read_snapshot(GOOD))

    def test_explicit_invalid_uv_never_falls_back(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "requirements.txt"
            path.write_text("idna==3.10\n", encoding="utf-8")
            with patch.object(lockfiles, "read_pins", side_effect=AssertionError("unexpected fallback")):
                with self.assertRaisesRegex(ValueError, "invalid uv TOML"):
                    read_snapshot(path, input_format="uv")
            result = subprocess.run(
                [sys.executable, "-B", "-m", "depbisect", "diff", str(path), str(path),
                 "--input-format", "uv", "--json"],
                cwd=ROOT, capture_output=True, text=True,
            )
            self.assertEqual(result.returncode, 2)
            self.assertIn("invalid uv TOML", result.stderr)
            self.assertEqual(result.stdout, "")

    def test_auto_mixed_formats_diff_but_not_bisect(self):
        with tempfile.TemporaryDirectory() as directory:
            flat = Path(directory) / "bad.txt"
            flat.write_text("certifi==2025.8.3\nidna==3.11\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["diff", str(GOOD), str(flat), "--input-format", "auto", "--json"]), 0)
            self.assertEqual(json.loads(output.getvalue()), [{"name": "idna", "before": "3.10", "after": "3.11"}])
            with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as exc:
                    main(["bisect", str(GOOD), str(flat), "--input-format", "auto",
                          "--project", directory, "--wheelhouse", directory, "--execute", "--test", "python"])
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("mixed snapshot formats", error.getvalue())
            runner.assert_not_called()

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
            'url = "https://files.pythonhosted.org/packages/ab/cd/foo_bar_baz_2-1.0-py3-none-any.whl", '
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

    def test_wheel_filename_mismatches_rejected(self):
        def make_lock(pkg_name, pkg_version, *wheel_filenames):
            wheels = ", ".join(
                f'{{ url = "https://files.pythonhosted.org/packages/ab/cd/{filename}", '
                f'hash = "sha256:{"a" * 64}" }}'
                for filename in wheel_filenames
            )
            return f"""
version = 1
revision = 5
requires-python = ">=3.11"

[[package]]
name = "app"
version = "0.1.0"
source = {{ virtual = "." }}
dependencies = [{{ name = "{pkg_name}" }}]

[[package]]
name = "{pkg_name}"
version = "{pkg_version}"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{wheels}]
"""

        cases = [
            ("certifi", "2025.8.3", ("idna-2025.8.3-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-3.11-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-3.10.1-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-3.10rc1-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-3.10.post1-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-3.10+local-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-1!3.10-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-1%213.10-py3-none-any.whl",)),
            ("idna", "3.10", ("sub%2Fidna-3.10-py3-none-any.whl",)),
            ("foo-bar", "1.0", ("foo-bar-1.0-py3-none-any.whl",)),
            ("foo-bar", "1.0", ("foobar-1.0-py3-none-any.whl",)),
            ("idna", "3.10", ("-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-3.10-1-extra-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-3.10-abc-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-3.10--py3-none-any.whl",)),
            ("idna", "3.10", ("_idna-3.10-py3-none-any.whl",)),
            ("idna", "3.10", ("idna_-3.10-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-notaversion-py3-none-any.whl",)),
            ("idna", "3.10", ("idna-3.10-py3-none-any.whl", "other-3.10-py3-none-any.whl")),
        ]
        for pkg_name, pkg_version, filenames in cases:
            with self.subTest(pkg_name=pkg_name, pkg_version=pkg_version, filenames=filenames):
                with self.assertRaisesRegex(ValueError, "wheel filename"):
                    self.parse_mutated(make_lock(pkg_name, pkg_version, *filenames))

    def test_wheel_filename_normalized_equivalence(self):
        def make_lock(pkg_name, pkg_version, wheel_filename):
            return f"""
version = 1
revision = 5
requires-python = ">=3.11"

[[package]]
name = "app"
version = "0.1.0"
source = {{ virtual = "." }}
dependencies = [{{ name = "{pkg_name}" }}]

[[package]]
name = "{pkg_name}"
version = "{pkg_version}"
source = {{ registry = "https://pypi.org/simple" }}
wheels = [{{ url = "https://files.pythonhosted.org/packages/ab/cd/{wheel_filename}", hash = "sha256:{"a" * 64}" }}]
"""

        cases = [
            ("Foo_bar.baz-2", "1.0.0", "foo_bar_baz_2-1.0-py3-none-any.whl", "foo-bar-baz-2", "foo_bar_baz_2-1.0-py3-none-any.whl"),
            ("Foo_bar.baz-2", "1.0", "FOO.BAR_baz.2-1.0.0-py2.py3-none-any.whl", "foo-bar-baz-2", "FOO.BAR_baz.2-1.0.0-py2.py3-none-any.whl"),
            ("demo", "1.0rc1", "demo-1.0c01-py3-none-any.whl", "demo", "demo-1.0c01-py3-none-any.whl"),
            ("demo", "1.0-1", "demo-1.0.post1-py3-none-any.whl", "demo", "demo-1.0.post1-py3-none-any.whl"),
            ("demo", "1.0.dev0", "demo-1.0dev-py3-none-any.whl", "demo", "demo-1.0dev-py3-none-any.whl"),
            ("demo", "0!1.0", "demo-v1.0.0-py3-none-any.whl", "demo", "demo-v1.0.0-py3-none-any.whl"),
            ("demo", "1!3.10", "demo-1%213.10-py3-none-any.whl", "demo", "demo-1!3.10-py3-none-any.whl"),
            ("demo", "1.0+local.1", "demo-1.0+LOCAL_01-py3-none-any.whl", "demo", "demo-1.0+LOCAL_01-py3-none-any.whl"),
            ("demo", "1.0+local.1", "demo-1.0%2Blocal.1-py3-none-any.whl", "demo", "demo-1.0+local.1-py3-none-any.whl"),
            ("idna", "3.10", "idna-3.10-1-py3-none-any.whl", "idna", "idna-3.10-1-py3-none-any.whl"),
            ("idna", "3.10", "idna-3.10-2a-py3-none-any.whl", "idna", "idna-3.10-2a-py3-none-any.whl"),
        ]
        for pkg_name, pkg_version, filename, expected_name, expected_artifact in cases:
            with self.subTest(pkg_name=pkg_name, pkg_version=pkg_version, filename=filename):
                snap = self.parse_mutated(make_lock(pkg_name, pkg_version, filename))
                self.assertEqual(snap.pins, {expected_name: pkg_version})
                self.assertEqual(snap.wheel_hashes[expected_name], ((expected_artifact, "a" * 64),))

    def test_requires_python_bound_order_normalization_and_boundaries(self):
        variants = (
            ">=3.11,<3.14",
            "<3.14,>=3.11",
            " < 3.14 , >= 3.11 ",
            " >= 3.11.0 , < 3.14.0 ",
            "\t<3.14.0,  >= 3.11 ",
        )
        snapshots = [
            self.parse_mutated(self.good_text.replace('requires-python = ">=3.11"', f'requires-python = "{spec}"', 1))
            for spec in variants
        ]
        forward = snapshots[0]
        self.assertEqual(forward.requires_python, ">=3.11.0,<3.14.0")
        self.assertEqual(forward.lower_python, (3, 11, 0))
        self.assertEqual(forward.upper_python, (3, 14, 0))
        for spec, snap in zip(variants, snapshots):
            with self.subTest(spec=spec):
                self.assertEqual(snap, forward)
                validate_pair(forward, snap, executing=True, python_info=(3, 11, 0, "final"))
                for accepted in ((3, 11, 0, "final"), (3, 12, 5, "final"), (3, 13, 9, "final")):
                    lockfiles.validate_snapshot(snap, python_info=accepted)
                for rejected in (
                    (3, 10, 9, "final"),
                    (3, 11, 0, "candidate"),
                    (3, 14, 0, "final"),
                    (3, 15, 0, "final"),
                ):
                    with self.assertRaisesRegex(ValueError, "does not satisfy uv lock range"):
                        lockfiles.validate_snapshot(snap, python_info=rejected)

        patch_forward = self.parse_mutated(
            self.good_text.replace('requires-python = ">=3.11"', 'requires-python = ">=3.11.2,<3.14.1"', 1)
        )
        patch_reversed = self.parse_mutated(
            self.good_text.replace('requires-python = ">=3.11"', 'requires-python = " < 3.14.1 , >= 3.11.2 "', 1)
        )
        self.assertEqual(patch_reversed, patch_forward)
        self.assertEqual(patch_reversed.requires_python, ">=3.11.2,<3.14.1")
        for snap in (patch_forward, patch_reversed):
            lockfiles.validate_snapshot(snap, python_info=(3, 11, 2, "final"))
            lockfiles.validate_snapshot(snap, python_info=(3, 14, 0, "final"))
            for rejected in ((3, 11, 1, "final"), (3, 14, 1, "final")):
                with self.assertRaisesRegex(ValueError, "does not satisfy uv lock range"):
                    lockfiles.validate_snapshot(snap, python_info=rejected)

    def test_requires_python_rejects_duplicate_contradictory_and_unsupported_bounds(self):
        cases = [
            (">=3.11,>=3.12", "duplicate"),
            (">=3.11,>=3.11", "duplicate"),
            ("<3.14,<3.15", "duplicate"),
            (">=3.11,<3.14,<3.15", "duplicate"),
            ("<3.14,>=3.11,<3.15", "duplicate"),
            ("<3.14,>=3.11,>=3.12", "duplicate"),
            (">=3.14,<3.11", "empty"),
            ("<3.11,>=3.14", "empty"),
            (">=3.11,<3.11", "empty"),
            ("<3.11,>=3.11", "empty"),
            ("<3.11.0,>=3.11", "empty"),
            ("<3.11.2,>=3.11.2", "empty"),
            ("<3.14", "requires-python"),
            ("", "requires-python"),
            ("   ", "requires-python"),
            ("^3.11", "requires-python"),
            ("~=3.11", "requires-python"),
            ("==3.11", "requires-python"),
            ("==3.11.*", "requires-python"),
            (">3.11,<3.14", "requires-python"),
            (">=3.11,<=3.14", "requires-python"),
            (">=3.11,!=3.12.0", "requires-python"),
            ("<3.14,!=3.12,>=3.11", "requires-python"),
            (">=3.11,", "requires-python"),
            (",>=3.11", "requires-python"),
            (">=3.11,,<3.14", "requires-python"),
            (">=3", "requires-python"),
            (">=3.11.0.1", "requires-python"),
            (">=3.11a1", "requires-python"),
            (">=3.11 <3.14", "requires-python"),
        ]
        for spec, message in cases:
            with self.subTest(spec=spec):
                mutated = self.good_text.replace('requires-python = ">=3.11"', f'requires-python = "{spec}"', 1)
                with self.assertRaisesRegex(ValueError, message):
                    self.parse_mutated(mutated)


if __name__ == "__main__":
    unittest.main()
