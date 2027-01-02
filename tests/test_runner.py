import base64
import csv
import hashlib
import io
import subprocess as subprocess_module
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch
import zipfile

from depbisect.core import Outcome
from depbisect.runner import Runner


class RunnerTests(unittest.TestCase):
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

    def test_installed_metadata_mismatch_is_unknown_with_synthetic_wheel(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = root / "project"
            wheels = root / "wheels"
            project.mkdir()
            wheels.mkdir()
            wheel = wheels / "demo_pkg-2.0-py3-none-any.whl"
            files = {
                "demo_pkg/__init__.py": "raise RuntimeError('package code must not be imported')\n",
                "demo_pkg-2.0.dist-info/METADATA": (
                    "Metadata-Version: 2.1\nName: demo-pkg\nVersion: 2.0\n\n"
                ),
                "demo_pkg-2.0.dist-info/WHEEL": (
                    "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
                ),
            }
            record = io.StringIO(newline="")
            writer = csv.writer(record, lineterminator="\n")
            for name, text in files.items():
                data = text.encode("utf-8")
                digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
                writer.writerow((name, f"sha256={digest}", len(data)))
            writer.writerow(("demo_pkg-2.0.dist-info/RECORD", "", ""))
            files["demo_pkg-2.0.dist-info/RECORD"] = record.getvalue()
            with zipfile.ZipFile(wheel, "w") as archive:
                for name, data in files.items():
                    archive.writestr(name, data)

            runner = Runner({"demo-pkg": "2.0"}, project, wheels, ["python", "unused.py"], 30,
                            verify_installed_pins=True)

            real_run = subprocess_module.run

            def install_then_change_metadata(args, **kwargs):
                completed = real_run(args, **kwargs)
                if args[1:3] == ["-m", "pip"] and args[3] == "install":
                    environment = Path(args[0]).parent.parent
                    metadata = next(environment.rglob("demo_pkg-2.0.dist-info/METADATA"))
                    metadata.write_text(
                        metadata.read_text(encoding="utf-8").replace("Version: 2.0", "Version: 1.0"),
                        encoding="utf-8",
                    )
                return completed

            with patch("depbisect.runner.subprocess.run", side_effect=install_then_change_metadata):
                result = runner(())
        self.assertEqual(result[0], Outcome.UNKNOWN)
        self.assertEqual(result.reason_code, "installed_metadata_mismatch")
        self.assertEqual(result[1],
                         "installed package metadata differs from requested pins: "
                         "demo-pkg expected 2.0, found 1.0")
