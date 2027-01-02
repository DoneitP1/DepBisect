import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from depbisect.__main__ import main


def patch_run(run):
    # Leave unrelated calls such as platform.system() on Windows alone.
    return patch(
        "depbisect.runner.subprocess",
        wraps=subprocess,
        run=run,
        DEVNULL=subprocess.DEVNULL,
        TimeoutExpired=subprocess.TimeoutExpired,
        SubprocessError=subprocess.SubprocessError,
    )


class ProjectSubdir(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.project = root / "repo"
        self.package = self.project / "packages" / "tiny app"
        self.package.mkdir(parents=True)
        self.shared = self.package.parent / "shared"
        self.shared.mkdir()
        (self.shared / "data.txt").write_text("fixture")
        (self.project / "config.txt").write_text("config")
        self.wheels = self.project / "wheels"
        self.wheels.mkdir()
        self.good, self.bad = root / "good.txt", root / "bad.txt"
        self.good.write_text("example==1\n")
        self.bad.write_text("example==2\n")

    def args(self, mode, subdir, command=(sys.executable, "check.py")):
        args = [mode, str(self.good)]
        if mode == "bisect":
            args.append(str(self.bad))
        args += ["--project", str(self.project)]
        if subdir is not None:
            args += ["--project-subdir", subdir]
        args += ["--wheelhouse", str(self.wheels), "--execute", "--json"]
        return [*args, "--test", *command]

    def test_only_test_command_runs_in_copied_package(self):
        (self.package / "check.py").write_text(
            "from pathlib import Path\n"
            "assert Path('../../config.txt').read_text() == 'config'\n"
            "fixture = Path('../shared/data.txt')\n"
            "assert fixture.read_text() == 'fixture'\n"
            "fixture.write_text('changed')\n"
        )
        phases = []

        def run_phase(command, *, cwd, check, **kwargs):
            if command[1:3] == ["-m", "pip"]:
                phases.append(command[3])
                self.assertTrue((cwd / "config.txt").is_file())
                self.assertNotEqual(cwd, self.project.resolve())
                return subprocess.CompletedProcess(command, 0)
            phases.append("test")
            self.assertNotEqual(cwd, self.package.resolve())
            result = subprocess.run(command, cwd=cwd, check=check, **kwargs)
            self.assertEqual(result.returncode, 0)
            return result

        # Stub the environment and pip, but execute check.py in the actual copy.
        with (
            patch("depbisect.runner.venv.EnvBuilder.create"),
            patch_run(run_phase),
        ):
            for mode, status in (
                ("probe", "PASS"),
                ("bisect", "REGRESSION_NOT_REPRODUCED"),
            ):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    main(self.args(mode, "packages/tiny app"))
                self.assertEqual(json.loads(output.getvalue())["status"], status)
        self.assertEqual(phases, ["install", "check", "test"] * 3)
        self.assertEqual((self.shared / "data.txt").read_text(), "fixture")

    def test_project_subdir_with_temporary_directory_inside_project(self):
        # Both the whole checkout and the selected test subdirectory may
        # contain the directory chosen for temporary probe workspaces.
        for relative in (Path("scratch"), Path("packages/tiny app/scratch")):
            scratch = self.project / relative
            scratch.mkdir()
            (scratch / "keep.txt").write_text("keep")
        (self.package / "check.py").write_text(
            "from pathlib import Path\n"
            "assert Path('../../config.txt').read_text() == 'config'\n"
            "assert Path('../shared/data.txt').read_text() == 'fixture'\n"
            "for folder in (Path('../../scratch'), Path('scratch')):\n"
            "    assert sorted(p.name for p in folder.iterdir()) == ['keep.txt']\n"
            "    assert (folder / 'keep.txt').read_text() == 'keep'\n"
        )

        for scratch in (self.project / "scratch", self.package / "scratch"):
            phases = []
            def run_phase(command, *, cwd, check, **kwargs):
                if command[1:3] == ["-m", "pip"]:
                    phases.append(command[3])
                    self.assertTrue((cwd / "config.txt").is_file())
                    self.assertNotEqual(cwd, self.project.resolve())
                    return subprocess.CompletedProcess(command, 0)
                phases.append("test")
                self.assertNotEqual(cwd, self.package.resolve())
                self.assertEqual(cwd.name, self.package.name)
                return subprocess.run(command, cwd=cwd, check=check, **kwargs)

            output = io.StringIO()
            with (
                self.subTest(scratch=scratch),
                patch.dict(os.environ, {"TMPDIR": str(scratch), "TMP": str(scratch),
                                        "TEMP": str(scratch)}),
                patch("depbisect.runner.tempfile.tempdir", None),
                patch("depbisect.runner.venv.EnvBuilder.create"),
                patch_run(run_phase),
                contextlib.redirect_stdout(output),
            ):
                main(self.args("probe", "packages/tiny app"))
            self.assertEqual(json.loads(output.getvalue())["status"], "PASS")
            self.assertEqual(phases, ["install", "check", "test"])
            self.assertEqual(list(scratch.iterdir()), [scratch / "keep.txt"])

    def test_executable_paths_in_the_copied_project(self):
        arguments = ["two words", "*.txt", "a&b"]
        for subdir in (None, "packages/tiny app"):
            for executable in (os.path.join(".", "check.exe"), "tools/check.exe", "check.exe", sys.executable):
                run = Mock(return_value=subprocess.CompletedProcess([], 0))
                with (
                    self.subTest(subdir=subdir, executable=executable),
                    patch("depbisect.runner.venv.EnvBuilder.create"),
                    patch_run(run),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    main(self.args("probe", subdir, [executable, *arguments]))
                    call = run.call_args
                    expected = executable
                    if os.name == "nt" and executable not in ("check.exe", sys.executable):
                        expected = str(call.kwargs["cwd"] / executable)
                    self.assertEqual(call.args[0], [expected, *arguments])

    def test_missing_outside_and_excluded_directories_are_rejected_before_setup(self):
        (self.project / "build").mkdir()
        invalid = ("", "gone", "config.txt", "..", str(self.package), "build", "wheels")
        for subdir in invalid:
            error = io.StringIO()
            with (
                self.subTest(subdir=subdir),
                patch("depbisect.runner.venv.EnvBuilder.create") as create,
                contextlib.redirect_stderr(error),
            ):
                with self.assertRaises(SystemExit) as exc:
                    main(self.args("probe", subdir))
                self.assertEqual(exc.exception.code, 2)
                self.assertIn("--project-subdir must", error.getvalue())
                create.assert_not_called()
