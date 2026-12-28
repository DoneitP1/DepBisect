import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main


class Wheels(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.wheelhouse = self.root / "wheels"
        self.wheelhouse.mkdir()

    def add(self, *names):
        for name in names:
            (self.wheelhouse / name).touch()

    def check(self, good, bad, *options, wheelhouse=None):
        for name, pins in (("good.txt", good), ("bad.txt", bad)):
            (self.root / name).write_text("\n".join(pins))
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), \
                patch("subprocess.Popen", side_effect=AssertionError("started a process")), \
                patch("socket.socket", side_effect=AssertionError("used the network")):
            try:
                code = main(["wheels", str(self.root / "good.txt"), str(self.root / "bad.txt"),
                             "--wheelhouse", str(wheelhouse or self.wheelhouse), *options])
            except SystemExit as exc:
                code = exc.code
        return code, output.getvalue(), errors.getvalue()

    def missing(self, *pins):
        report = json.loads(self.check(pins, pins, "--json")[1])
        return [f"{wheel['name']}=={wheel['version']}" for wheel in report["missing"]]

    def test_everything_present(self):
        self.add("demo-1.0-py3-none-any.whl", "demo-2.0-py3-none-any.whl", "other-3-1-cp312-cp312-win_amd64.whl")
        code, output, _ = self.check(["demo==1.0", "other==3"], ["demo==2.0", "other==3"])
        self.assertEqual(code, 0)
        self.assertIn("Every pin has a matching wheel file name", output)
        self.assertIn("compatibility and integrity were not verified", output)

    def test_missing_pairs_name_the_snapshots(self):
        self.add("demo-1.0-py3-none-any.whl")
        good, bad = ["demo==1.0", "shared==1"], ["demo==2.0", "shared==1"]
        code, output, _ = self.check(good, bad)
        self.assertEqual(code, 1)
        self.assertIn("Missing: demo==2.0 (bad)\nMissing: shared==1 (good, bad)\n", output)
        self.assertNotIn("demo==1.0", output)

        code, output, _ = self.check(good, bad, "--json")
        report = json.loads(output)
        self.assertEqual(code, 1)
        self.assertEqual((report["status"], report["checked"], report["invalid_filenames"]), ("MISSING", 3, []))
        self.assertEqual(report["missing"], [
            {"name": "demo", "version": "2.0", "snapshots": ["bad"]},
            {"name": "shared", "version": "1", "snapshots": ["good", "bad"]},
        ])

    def test_names_and_versions_are_normalized(self):
        self.add("Foo_Bar.baz-1.0.0-py3-none-any.whl", "pre-2.0rc1-py3-none-any.whl",
                 "post-1.0.post2-py3-none-any.whl", "dev-1.0.dev3-py3-none-any.whl",
                 "epoch-1!2.0-py3-none-any.whl", "torch-2.1.0+cu118-cp311-cp311-linux_x86_64.whl")
        self.assertEqual(self.missing("foo-bar-baz==1.0", "pre==2.0.0-preview_1", "post==1.0-2", "dev==v1.dev03",
                                      "epoch==1!2", "torch==2.1"), [])
        self.assertEqual(self.missing("torch==2.1.0+CU118"), [])

    def test_different_versions_do_not_match(self):
        self.add("a-1.0-py3-none-any.whl", "b-1.0rc1-py3-none-any.whl", "c-1.0+cpu-py3-none-any.whl",
                 "d-1.0.post0-py3-none-any.whl")
        pins = ["a==1.0.1", "b==1.0", "c==1.0+cu118", "d==1.0"]
        self.assertEqual(self.missing(*pins), pins)
        self.assertEqual(self.missing("a==1!1.0"), ["a==1!1.0"])
        self.assertEqual(self.missing("a==1.0+cpu"), ["a==1.0+cpu"])

    def test_compressed_tags_and_build_numbers_are_valid(self):
        self.add("a-1-py2.py3-none-any.whl", "b-1-2_x-cp312-abi3-manylinux_2_17_x86_64.manylinux2014_x86_64.whl",
                 "c-1-CP312-cp312-macosx_10_9_universal2.WHL")
        self.assertEqual(self.missing("a==1", "b==1", "c==1"), [])

    def test_invalid_filenames_are_reported_and_not_counted(self):
        invalid = ["demo-1.0.whl", "demo-1.0-py3-none.whl", "demo-one-py3-none-any.whl",
                   "demo-1.0-x1-py3-none-any.whl", "_demo-1.0-py3-none-any.whl",
                   "demo-1.0-py 3-none-any.whl", "demo-1.0-py3-none-any .whl", "demo-1.0-py3-no+ne-any.whl",
                   "demo-1.0-py2..py3-none-any.whl", "demo-1.0-py3-none-.any.whl", "demo-1.0-1 a-py3-none-any.whl",
                   "demo-1.0-pyé-none-any.whl"]
        self.add(*invalid, "demo-1.0.tar.gz", "demo-1.0-py3-none-any.whl.part", "README.txt")
        (self.wheelhouse / "demo-1.0-py3-none-any.whl").mkdir()
        code, output, _ = self.check(["demo==1.0"], ["demo==1.0"], "--json")
        report = json.loads(output)
        self.assertEqual(code, 1)
        self.assertEqual(report["invalid_filenames"], sorted(invalid))
        self.assertIn(f"Ignored, not a valid wheel file name: {invalid[0]}\n",
                      self.check(["demo==1.0"], ["demo==1.0"])[1])

    def test_usage_errors(self):
        code, _, errors = self.check(["demo==1"], ["demo==1"], wheelhouse=self.root / "none")
        self.assertEqual((code, "--wheelhouse must be a directory" in errors), (2, True))
        code, _, errors = self.check(["demo>=1"], ["demo==1"])
        self.assertEqual((code, "expected an exact name==version pin" in errors), (2, True))
        code, _, errors = self.check(["demo==1"], ["demo==1"], "--", "x")
        self.assertEqual((code, "unexpected test arguments" in errors), (2, True))


if __name__ == "__main__":
    unittest.main()
