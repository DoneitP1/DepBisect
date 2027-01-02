import contextlib
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect import lockfiles
from depbisect.__main__ import main

UV_LOCK = Path(__file__).parent / "fixtures" / "good.uv.lock"


class Validate(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for target in ("depbisect.__main__.Runner", "subprocess.run", "subprocess.Popen",
                       "socket.socket", "venv.EnvBuilder"):
            patcher = patch(target, side_effect=AssertionError(f"validate used {target}"))
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, content):
        path = self.root / name
        path.write_bytes(content.encode())
        return path

    def valid(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["validate", *map(str, args)]), 0)
        return output.getvalue()

    def invalid(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), \
                self.assertRaises(SystemExit) as caught:
            main(["validate", *map(str, args)])
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(output.getvalue(), "")
        return errors.getvalue()

    def test_flat_snapshot(self):
        path = self.write("pins.txt", "# comment\nFoo_bar==1\nbaz==2\n")
        self.assertEqual(self.valid(path), (
            "Status: VALID | format: flat | packages: 2\n"
            "Roles: unknown (flat snapshots do not record them)\n"
        ))
        self.assertEqual(json.loads(self.valid(path, "--json")), {
            "status": "VALID",
            "snapshot_sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
            "snapshot": {"format": "flat", "packages": 2, "root_project": None,
                         "requires_python": None, "roles": None},
        })

    @unittest.skipIf(lockfiles.tomllib is None, "uv.lock parsing requires Python 3.11+")
    def test_uv_snapshot(self):
        text = self.valid(UV_LOCK)
        self.assertIn("Status: VALID | format: uv | packages: 2\n", text)
        self.assertIn("Root project: depbisect-lock-example | requires-python: >=3.11.0\n", text)
        self.assertIn("Roles: direct=2, transitive=0\n", text)
        # idna becomes a dependency of certifi instead of the root project.
        lock = UV_LOCK.read_text(encoding="utf-8")
        lock = lock.replace('    { name = "idna" },\n', "")
        lock = lock.replace('    { name = "idna", specifier = "==3.10" },\n', "")
        lock = lock.replace('version = "2025.8.3"\n',
                            'version = "2025.8.3"\ndependencies = [{ name = "idna" }]\n')
        report = json.loads(self.valid(self.write("transitive.lock", lock), "--json"))
        self.assertEqual(report["snapshot"]["roles"], {"direct": 1, "transitive": 1})

    @unittest.skipIf(lockfiles.tomllib is None, "uv.lock parsing requires Python 3.11+")
    def test_uv_range_does_not_have_to_match_the_running_python(self):
        lock = UV_LOCK.read_text(encoding="utf-8").replace(">=3.11", ">=3.99")
        self.assertIn(">=3.99.0", self.valid(self.write("future.lock", lock)))

    @unittest.skipIf(lockfiles.tomllib is None, "uv.lock parsing requires Python 3.11+")
    def test_explicit_format(self):
        flat = self.write("pins.lock", "foo==1\n")
        self.invalid(flat)
        self.assertIn("format: flat", self.valid(flat, "--input-format", "flat"))
        uv = self.write("uv.txt", UV_LOCK.read_text(encoding="utf-8"))
        self.invalid(uv)
        self.assertIn("format: uv", self.valid(uv, "--input-format", "uv"))

    def test_malformed_flat_snapshots(self):
        for content, message in (
            ("foo==1\nbar>=2\n", "pins.txt:2: expected an exact name==version pin"),
            ("foo==1\nFoo==2\n", "pins.txt:2: duplicate package foo"),
        ):
            with self.subTest(content=content):
                self.assertIn(message, self.invalid(self.write("pins.txt", content)))

    @unittest.skipIf(lockfiles.tomllib is None, "uv.lock parsing requires Python 3.11+")
    def test_malformed_uv_snapshots(self):
        lock = UV_LOCK.read_text(encoding="utf-8")
        for content, message in (
            ("version = [", "bad.lock"),
            (lock.replace("version = 1\n", "version = 2\n", 1), "unsupported uv lock version"),
            (lock.replace('source = { virtual = "." }', 'source = { editable = "." }'),
             "is not locked to the public PyPI registry"),
        ):
            with self.subTest(message=message):
                self.assertIn(message, self.invalid(self.write("bad.lock", content), "--json"))

    @unittest.skipIf(lockfiles.tomllib is None, "uv.lock parsing requires Python 3.11+")
    def test_optional_wheel_size_accepts_positive_integer_or_omission(self):
        lock = UV_LOCK.read_text(encoding="utf-8")
        self.assertIn("size = 70442, ", lock)
        expected = "Status: VALID | format: uv | packages: 2"
        for size in ("", "size = 1, ", "size = 70442, ", "size = 9223372036854775807, "):
            with self.subTest(size=size):
                path = self.write("size.lock", lock.replace("size = 70442, ", size))
                self.assertIn(expected, self.valid(path))

    @unittest.skipIf(lockfiles.tomllib is None, "uv.lock parsing requires Python 3.11+")
    def test_invalid_wheel_sizes_are_rejected(self):
        lock = UV_LOCK.read_text(encoding="utf-8")
        self.assertIn("size = 70442, ", lock)
        for size in ("0", "-1", "1.0", "1.5", "true", "false", '"70442"', "nan", "inf", "[]", "{}"):
            with self.subTest(size=size):
                path = self.write("size.lock", lock.replace("size = 70442, ", f"size = {size}, "))
                self.assertIn("size.lock: idna has invalid wheel size metadata", self.invalid(path))

    def test_missing_file_and_test_arguments(self):
        self.assertIn("missing.txt", self.invalid(self.root / "missing.txt"))
        path = self.write("pins.txt", "foo==1\n")
        self.assertIn("unexpected test arguments", self.invalid(path, "--", "-q"))


if __name__ == "__main__":
    unittest.main()
