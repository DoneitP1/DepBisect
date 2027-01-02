from collections import deque
import ntpath
import os
import tempfile
import unittest
from pathlib import Path, PureWindowsPath
from subprocess import CompletedProcess, TimeoutExpired
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch

from depbisect.core import Outcome
from depbisect.runner import Runner


class RunnerTests(unittest.TestCase):
    def test_invalid_constructor_arguments_fail_before_probe_setup(self):
        valid_command = ["python", "test.py"]
        cases = [
            (command, 10, "command") for command in (
                [], (), None, "", "python test.py", b"python", ["", "test.py"],
                ["python", None], ["python", 1], ["py\0thon"],
                ["python", "test\0.py"], ["python", b"test\0.py"],
                {"python": "test.py"}, {"python", "test.py"},
            )
        ] + [
            (valid_command, timeout, "timeout") for timeout in (
                True, False, 0, -1, float("nan"), float("inf"), -float("inf"),
                None, "10", 10 ** 1000,
            )
        ]
        with tempfile.TemporaryDirectory() as tmp:
            with patch("depbisect.runner.tempfile.TemporaryDirectory") as allocate, \
                    patch("depbisect.runner.copy_project") as copy, \
                    patch("depbisect.runner.venv.EnvBuilder.create") as create:
                for command, timeout, message in cases:
                    with self.subTest(command=command, timeout=timeout):
                        with self.assertRaisesRegex(ValueError, message):
                            Runner({}, Path(tmp), None, command, timeout)
                allocate.assert_not_called()
                copy.assert_not_called()
                create.assert_not_called()

    def test_constructor_preserves_valid_multi_argument_command(self):
        class Argv:
            def __init__(self, values):
                self.values = values

            def __len__(self):
                return len(self.values)

            def __getitem__(self, index):
                return self.values[index]

        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            for command in (["python", "test.py", "--flag", ""],
                            ("python", Path("test.py"), "--flag", ""),
                            deque(["python", "test.py", "--flag", ""]),
                            Argv(["python", "test.py", "--flag", ""])):
                with self.subTest(command=command):
                    runner = Runner({}, project, None, command, 1.5)
                    with patch("depbisect.runner.venv.EnvBuilder.create"), \
                            patch("depbisect.runner.subprocess.run",
                                  return_value=CompletedProcess([], 0)) as run:
                        result = runner(())
                    self.assertEqual(result, (Outcome.PASS, "test exit 0"))
                    self.assertEqual(run.call_args.args[0][1:], list(command)[1:])
                    self.assertEqual(run.call_args.kwargs["timeout"], 1.5)

    def test_windows_relative_executable_resolution_for_direct_argv(self):
        class PathArgument:
            def __init__(self, value):
                self.value = value

            def __fspath__(self):
                return self.value

        # Exercise the Windows path branch without replacing the host's Path
        # class or attempting to execute a Windows binary on another OS.
        windows_os = SimpleNamespace(name="nt", path=ntpath, pathsep=";",
                                     defpath=ntpath.defpath, devnull=os.devnull,
                                     environ=os.environ, fspath=os.fspath,
                                     fsdecode=os.fsdecode)
        relative = "test tools/check.exe"
        absolute = r"C:\test tools\check.exe"
        cases = [(value, True) for value in (
            relative, Path(relative), os.fsencode(relative),
            PathArgument(relative), PathArgument(os.fsencode(relative)),
            r".\check.exe",
        )] + [(value, False) for value in (
            "check.exe", b"check.exe", Path("check.exe"),
            absolute, os.fsencode(absolute),
            PathArgument(absolute), PathArgument(os.fsencode(absolute)),
            r"C:tools\check.exe", r"\\server\share\check.exe",
        )]
        arguments = ["two words", b"a&b", PathArgument(""), PathArgument(b"")]
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / "nested app").mkdir()
            for subdir in (None, "nested app"):
                for executable, resolve in cases:
                    # Simulate Windows path parsing for the executable only.
                    # Temporary directories must remain native filesystem Paths.
                    def platform_path(value):
                        if value is executable:
                            return PureWindowsPath(value)
                        return Path(value)

                    windows_pathlib = SimpleNamespace(Path=platform_path,
                                                      PureWindowsPath=PureWindowsPath)
                    with self.subTest(subdir=subdir, executable=executable), \
                            patch("depbisect.runner.os", windows_os), \
                            patch("depbisect.runner.pathlib", windows_pathlib), \
                            patch("depbisect.runner.venv.EnvBuilder.create"), \
                            patch("depbisect.runner.subprocess.run",
                                  return_value=CompletedProcess([], 0)) as run:
                        result = Runner({}, project, None, [executable, *arguments], 10,
                                        project_subdir=subdir)(())
                        self.assertEqual(result, (Outcome.PASS, "test exit 0"))
                        call = run.call_args
                        expected = str(call.kwargs["cwd"] / os.fsdecode(executable)) if resolve else executable
                        self.assertEqual(call.args[0], [expected, *arguments])

    def test_windows_undecodable_bytes_fail_before_probe_setup(self):
        # Windows subprocess.list2cmdline uses os.fsdecode for argv elements.
        # Model the decoder's failure here without requiring a Windows host.
        def windows_fsdecode(value):
            value = os.fspath(value)
            return value.decode("utf-8", "surrogatepass") if isinstance(value, bytes) else value

        windows_os = SimpleNamespace(name="nt", fspath=os.fspath, fsdecode=windows_fsdecode)
        with tempfile.TemporaryDirectory() as tmp:
            with patch("depbisect.runner.os", windows_os), \
                    patch("depbisect.runner.tempfile.TemporaryDirectory") as allocate:
                for command in ([b"bad\xff.exe"], ["python", b"bad\xff"]):
                    with self.subTest(command=command), self.assertRaisesRegex(ValueError, "command"):
                        Runner({}, Path(tmp), None, command, 10)
                allocate.assert_not_called()

    def test_only_the_selected_nested_wheelhouse_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            nested = project / "fixtures" / "wheels"
            other = project / "other" / "wheels"
            external = root / "wheels"
            for folder in (nested, other, external):
                folder.mkdir(parents=True)
                (folder / "sample.whl").write_bytes(b"synthetic")
            (nested.parent / "keep.txt").write_text("keep")
            (project / "test.py").touch()

            for selected in (nested, external, project, None):
                with self.subTest(wheelhouse=selected):
                    runner = Runner({"example": "1"}, project, selected, ["python", "test.py"], 10)

                    def check_copy(args, *, cwd, **kwargs):
                        if "install" in args:
                            if selected is None:
                                self.assertNotIn("--find-links", args)
                            else:
                                self.assertEqual(args[args.index("--find-links") + 1], str(selected.resolve()))
                        self.assertTrue((cwd / "test.py").is_file())
                        self.assertEqual((cwd / "fixtures/keep.txt").read_text(), "keep")
                        self.assertEqual((cwd / "other/wheels/sample.whl").read_bytes(), b"synthetic")
                        self.assertEqual((cwd / "fixtures/wheels").exists(), selected != nested)
                        return CompletedProcess(args, 0)

                    with patch("depbisect.runner.venv.EnvBuilder.create"), \
                            patch("depbisect.runner.subprocess.run", side_effect=check_copy):
                        self.assertEqual(runner(()), (Outcome.PASS, "test exit 0"))
                    self.assertEqual((nested / "sample.whl").read_bytes(), b"synthetic")

    def test_temporary_directory_inside_project_is_not_copied(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            scratch = project / "scratch"
            scratch.mkdir(parents=True)
            (scratch / "keep.txt").write_text("keep")
            (project / "test.py").touch()
            runner = Runner({}, project, None, ["python", "test.py"], 10)

            def check_copy(args, *, cwd, **kwargs):
                self.assertTrue((cwd / "test.py").is_file())
                self.assertEqual((cwd / "scratch/keep.txt").read_text(), "keep")
                self.assertEqual(list((cwd / "scratch").iterdir()),
                                 [cwd / "scratch/keep.txt"])
                return CompletedProcess(args, 0)

            with patch("depbisect.runner.tempfile.tempdir", str(scratch)), \
                    patch("depbisect.runner.venv.EnvBuilder.create"), \
                    patch("depbisect.runner.subprocess.run", side_effect=check_copy):
                self.assertEqual(runner(()), (Outcome.PASS, "test exit 0"))

    def test_timeout_reasons_identify_the_phase_without_command_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            project.mkdir()
            runner = Runner({"example": "1.0"}, project, root, ["python", "test.py"], 10)
            ok = CompletedProcess([], 0)
            timeout = TimeoutExpired("private command", 10, output=b"private output")
            for phase, results in [
                ("package installation", [timeout]),
                ("dependency check", [ok, timeout]),
                ("test command", [ok, ok, timeout]),
            ]:
                with self.subTest(phase=phase), patch("depbisect.runner.venv.EnvBuilder.create"), \
                        patch("depbisect.runner.subprocess.run", side_effect=results):
                    self.assertEqual(runner(()), (Outcome.UNKNOWN, f"{phase} timed out"))

    def test_phase_seconds_cover_only_the_phases_that_were_reached(self):
        ok, failed = CompletedProcess([], 0), CompletedProcess([], 1)
        timeout = TimeoutExpired("private command", 10, output=b"private output")
        setup = {"setup": 1}
        install = {**setup, "install": 2}
        check = {**install, "dependency_check": 4}
        every = {**check, "test": 8}
        pins, none = {"example": "1.0"}, {}
        cases = [
            ("pass", pins, None, [ok, ok, ok], "test exit 0", every),
            ("fail", pins, None, [ok, ok, failed], "test exit 1", every),
            ("test timeout", pins, None, [ok, ok, timeout], "test command timed out", every),
            ("missing test command", pins, None, [ok, ok, FileNotFoundError()],
             "test command executable not found", every),
            ("inconsistent", pins, None, [ok, failed], "dependency constraints are inconsistent", check),
            ("check timeout", pins, None, [ok, timeout], "dependency check timed out", check),
            ("install failure", pins, None, [failed], "package installation failed", install),
            ("install timeout", pins, None, [timeout], "package installation timed out", install),
            ("setup error", pins, PermissionError(), [], "PermissionError", setup),
            ("no pins", none, None, [ok, ok], "test exit 0", {"setup": 1, "dependency_check": 2, "test": 4}),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            for label, snapshot, setup_error, results, reason, expected in cases:
                # Each phase takes twice as long as the one before, with a gap of 100 between phases.
                ticks = [t for i in range(4) for t in (100 * i, 100 * i + 2 ** i)]
                with self.subTest(label), \
                        patch("depbisect.runner.copy_project"), \
                        patch("depbisect.runner.venv.EnvBuilder.create", side_effect=setup_error), \
                        patch("depbisect.runner.subprocess.run", side_effect=results), \
                        patch("depbisect.runner.monotonic", side_effect=ticks):
                    result = Runner(snapshot, Path(tmp), None, ["python", "test.py"], 10)(())
                    self.assertEqual(result[1], reason)
                    self.assertEqual(result.phase_seconds, expected)
                    self.assertEqual(list(result.phase_seconds), list(expected))

    def test_phase_seconds_when_the_search_deadline_passes(self):
        # The time allowance runs out while the package installation is running.
        with tempfile.TemporaryDirectory() as tmp:
            left = iter([9, 9, 9, 9, 9, 0])
            deadline = SimpleNamespace(remaining=lambda: next(left))
            with patch("depbisect.runner.copy_project"), \
                    patch("depbisect.runner.subprocess.run", return_value=CompletedProcess([], 0)):
                result = Runner({"example": "1.0"}, Path(tmp), None, ["python", "test.py"], 10,
                                deadline=deadline)(())
        self.assertEqual((result.phase, result.reason_code), ("install", "time_budget_exhausted"))
        self.assertEqual(list(result.phase_seconds), ["setup", "install"])

    def test_probe_can_start_the_fresh_environment_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            (project / "check.py").write_text(
                "import os, sys\n"
                "from pathlib import Path\n"
                "assert sys.prefix != sys.base_prefix\n"
                "assert Path(sys.prefix).samefile(os.environ['VIRTUAL_ENV'])\n",
                encoding="utf-8",
            )
            runner = Runner({}, project, None, ["python", "check.py"], 30)
            started = monotonic()
            result = runner(())
            elapsed = monotonic() - started
            self.assertEqual(result, (Outcome.PASS, "test exit 0"))
            self.assertEqual(list(result.phase_seconds), ["setup", "dependency_check", "test"])
            self.assertTrue(all(seconds > 0 for seconds in result.phase_seconds.values()))
            self.assertLessEqual(sum(result.phase_seconds.values()), elapsed)
