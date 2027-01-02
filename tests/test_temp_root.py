import io
import json
import pathlib
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

from depbisect.__main__ import main
from depbisect.core import Outcome
from depbisect.runner import Runner


class TempRootTests(unittest.TestCase):
    def _make_project(self, root):
        project = root / "project"
        project.mkdir()
        (project / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        return project

    def _make_snapshots(self, root):
        good = root / "good.txt"
        bad = root / "bad.txt"
        good.write_text("", encoding="utf-8")
        bad.write_text("", encoding="utf-8")
        return good, bad

    def test_default_temp_root_is_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = self._make_project(pathlib.Path(tmp))
            runner = Runner({}, project, None, ["python", "-c", "pass"], timeout=30)
            self.assertIsNone(runner.temp_root)

    def test_uses_custom_temp_root_with_spaces_and_preserves_other_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            project = self._make_project(base)
            temp_root = base / "custom temp root"
            temp_root.mkdir()
            sentinel = temp_root / "keep.txt"
            sentinel.write_text("untouched", encoding="utf-8")

            cmd = [
                "python", "-c",
                "import os, pathlib, sys; "
                "td = pathlib.Path(os.environ['TMPDIR']).resolve(); "
                "print(td); "
                "assert td.parent == pathlib.Path(sys.argv[1]).resolve(); "
                "marker = pathlib.Path(sys.argv[2]); "
                "marker.open('a', encoding='utf-8').write(str(td) + '\\n')",
                str(temp_root),
                str(base / "seen.txt"),
            ]
            runner = Runner({}, project, None, cmd, timeout=60, temp_root=temp_root)
            self.assertEqual(runner.temp_root, temp_root.resolve())

            first = runner([])
            second = runner([])
            self.assertEqual(first.outcome if hasattr(first, "outcome") else first[0], Outcome.PASS)
            self.assertEqual(second.outcome if hasattr(second, "outcome") else second[0], Outcome.PASS)

            seen = (base / "seen.txt").read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(seen), 2)
            self.assertNotEqual(seen[0], seen[1])
            self.assertEqual([p.name for p in temp_root.iterdir()], ["keep.txt"])
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "untouched")

    def test_cleans_up_temp_subdir_after_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            project = self._make_project(base)
            temp_root = base / "probe tmp"
            temp_root.mkdir()
            sentinel = temp_root / "keep.txt"
            sentinel.write_text("stay", encoding="utf-8")

            runner = Runner({}, project, None, ["python", "-c", "import sys; sys.exit(1)"],
                            timeout=60, temp_root=temp_root)
            outcome, _ = runner([])
            self.assertEqual(outcome, Outcome.FAIL)
            self.assertEqual([p.name for p in temp_root.iterdir()], ["keep.txt"])

    def test_rejects_missing_directory_and_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            project = self._make_project(base)
            missing = base / "does-not-exist"
            with self.assertRaisesRegex(ValueError, "--temp-root"):
                Runner({}, project, None, ["python", "-c", "pass"], timeout=30, temp_root=missing)

            not_dir = base / "a-file"
            not_dir.write_text("x", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "--temp-root"):
                Runner({}, project, None, ["python", "-c", "pass"], timeout=30, temp_root=not_dir)

    def test_rejects_overlap_with_project_and_wheelhouse(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            project = self._make_project(base)
            nested_in_project = project / "tmp"
            nested_in_project.mkdir()
            wheelhouse = base / "wheelhouse"
            wheelhouse.mkdir()
            nested_in_wh = wheelhouse / "tmp"
            nested_in_wh.mkdir()

            for bad_root in (project, nested_in_project, wheelhouse, nested_in_wh, base):
                with self.subTest(bad_root=bad_root):
                    if bad_root == base:
                        # base contains wheelhouse, which overlaps
                        with self.assertRaisesRegex(ValueError, "--wheelhouse"):
                            Runner({}, project, wheelhouse, ["python", "-c", "pass"],
                                   timeout=30, temp_root=bad_root)
                    elif bad_root in (project, nested_in_project):
                        with self.assertRaisesRegex(ValueError, "--project"):
                            Runner({}, project, None, ["python", "-c", "pass"],
                                   timeout=30, temp_root=bad_root)
                    else:
                        with self.assertRaisesRegex(ValueError, "--wheelhouse"):
                            Runner({}, project, wheelhouse, ["python", "-c", "pass"],
                                   timeout=30, temp_root=bad_root)

    def test_cli_probe_and_bisect_accept_temp_root_and_reject_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = pathlib.Path(tmp)
            project = self._make_project(base)
            good, bad = self._make_snapshots(base)
            temp_root = base / "cli temp dir"
            temp_root.mkdir()
            wheelhouse = base / "wheelhouse"
            wheelhouse.mkdir()

            check_script = project / "check.py"
            check_script.write_text(
                "import os, pathlib, sys\n"
                "td = pathlib.Path(os.environ['TMPDIR']).resolve()\n"
                "expected = pathlib.Path(sys.argv[1]).resolve()\n"
                "assert td.parent == expected, (td, expected)\n",
                encoding="utf-8",
            )

            out = io.StringIO()
            with redirect_stdout(out):
                code = main([
                    "probe", str(good), "--project", str(project),
                    "--wheelhouse", str(wheelhouse), "--temp-root", str(temp_root), "--python", sys.executable,
                    "--execute", "--test", "python", "check.py", str(temp_root),
                ])
            self.assertEqual(code, 0)
            self.assertEqual(list(temp_root.iterdir()), [])

            err = io.StringIO()
            with redirect_stderr(err), self.assertRaises(SystemExit) as ctx:
                main([
                    "bisect", str(good), str(bad),
                    "--project", str(project), "--wheelhouse", str(wheelhouse), "--temp-root", str(base / "missing"),
                    "--execute", "--test", "python", "check.py", str(temp_root),
                ])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("--temp-root", err.getvalue())


if __name__ == "__main__":
    unittest.main()
