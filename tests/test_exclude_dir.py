import contextlib
import io
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.core import Outcome
from depbisect.runner import Runner


class ExcludeDir(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.project = self.root / "project"
        self.files = ("test.py", "data/big/a.bin", "data/small/b.txt", "other/data/big/c.txt", "other/big/d.txt")
        for name in self.files:
            path = self.project / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
        (self.root / "outside").mkdir()
        self.snapshot = self.root / "pins.txt"
        self.snapshot.write_text("demo==1\n")

    def copied(self, *directories):
        """Return the files that the test command can see."""
        seen = set()

        def look(args, *, cwd, **kwargs):
            seen.update(p.relative_to(cwd).as_posix() for p in cwd.rglob("*") if p.is_file())
            return CompletedProcess(args, 0)

        runner = Runner({}, self.project, None, ["python", "test.py"], 10,
                        exclude_dirs=[Path(d) for d in directories])
        with patch("depbisect.runner.venv.EnvBuilder.create"), \
                patch("depbisect.runner.subprocess.run", side_effect=look):
            self.assertEqual(runner(()), (Outcome.PASS, "test exit 0"))
        return seen

    def run_cli(self, *options, mode="probe"):
        snapshots = [str(self.snapshot)] * (2 if mode == "bisect" else 1)
        errors = io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stderr(errors), \
                contextlib.redirect_stdout(io.StringIO()):
            runner.return_value.return_value = (Outcome.PASS, "test exit 0")
            try:
                code = main([mode, *snapshots, "--project", str(self.project), "--execute", "--allow-index",
                             *options, "--test", "python", "test.py"])
            except SystemExit as exc:
                code = exc.code
        return code, runner, errors.getvalue()

    def test_everything_is_copied_by_default(self):
        self.assertEqual(self.copied(), set(self.files))

    def test_only_the_named_directory_is_skipped(self):
        self.assertEqual(self.copied("data/big"), set(self.files) - {"data/big/a.bin"})
        self.assertEqual(self.copied("data"), set(self.files) - {"data/big/a.bin", "data/small/b.txt"})
        self.assertEqual(self.copied("./data/small/", "other/data"),
                         set(self.files) - {"data/small/b.txt", "other/data/big/c.txt"})
        for name in self.files:
            self.assertEqual((self.project / name).read_text(), name)

    def test_cli_passes_the_directories_to_the_runner(self):
        for mode in ("probe", "bisect"):
            with self.subTest(mode=mode):
                _, runner, _ = self.run_cli("--exclude-dir", "data/big", "--exclude-dir", "other", mode=mode)
                self.assertEqual(runner.call_args.kwargs, 
                                 {"project_subdir": None, "exclude_dirs": [Path("data/big"), Path("other")]})

    def probe_in(self, subdir, *options):
        self.snapshot.write_text("")
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            try:
                main(["probe", str(self.snapshot), "--project", str(self.project), "--project-subdir", subdir,
                      "--wheelhouse", str(self.root), "--execute", "--json", *options, "--test", "python", "check.py"])
            except SystemExit:
                return None, errors.getvalue()
        return json.loads(output.getvalue())["status"], ""

    def test_real_probe_combines_exclusion_and_project_subdir(self):
        (self.project / "data" / "check.py").write_text(
            "from pathlib import Path\n"
            "assert Path('small/b.txt').is_file() and Path('../other/big/d.txt').is_file()\n"
            "assert not Path('big').exists()\n")
        # Excluded paths are relative to the project, not to the subdirectory.
        self.assertEqual(self.probe_in("data", "--exclude-dir", "data/big"), ("PASS", ""))
        self.assertEqual(self.probe_in("data"), ("FAIL", ""))

    def test_project_subdir_must_not_be_excluded(self):
        for excluded in ("data", "data/small"):
            status, errors = self.probe_in("data/small", "--exclude-dir", excluded)
            self.assertIsNone(status)
            self.assertIn("--project-subdir must be a relative directory in the project copy", errors)

    def test_invalid_directories_are_usage_errors(self):
        for value in (".", "", "..", "../outside", "data/../../outside", "data/../other", "missing", "test.py",
                      "test.py/sub", str(self.root / "outside"), str(self.project / "data")):
            for mode in ("probe", "bisect"):
                with self.subTest(value=value, mode=mode):
                    code, runner, errors = self.run_cli("--exclude-dir", value, mode=mode)
                    self.assertEqual(code, 2)
                    self.assertIn("--exclude-dir: excluded directory", errors)
                    runner.assert_not_called()

    def test_link_out_of_the_project_is_rejected(self):
        link = self.project / "link"
        try:
            os.symlink(self.root / "outside", link, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"cannot create a symbolic link: {exc}")
        code, _, errors = self.run_cli("--exclude-dir", "link")
        self.assertEqual(code, 2)
        self.assertIn("must be inside the project", errors)


if __name__ == "__main__":
    unittest.main()
