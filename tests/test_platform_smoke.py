"""A portable subprocess CLI smoke test, using only a trusted local fixture."""
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest
import venv

from depbisect.core import Outcome
from depbisect.runner import Runner


class PlatformSmoke(unittest.TestCase):
    @unittest.skipUnless(sys.platform == "win32", "Windows executable lookup ignores cwd")
    def test_relative_executable_runs_from_copied_project_root(self):
        with tempfile.TemporaryDirectory(prefix="depbisect smoke ") as directory:
            root = Path(directory)
            project = root / "sample project"
            project.mkdir()
            snapshot = root / "empty.txt"
            snapshot.touch()
            wheels = root / "wheels"
            wheels.mkdir()
            # Give the fixture a real Windows executable without building or downloading one.
            venv.EnvBuilder(with_pip=False).create(project / "test tools")
            executable = Path("test tools/Scripts/python.exe")
            (project / "check.py").write_text(
                "from pathlib import Path\n"
                "import sys\n"
                "assert Path(sys.executable).samefile('test tools/Scripts/python.exe')\n"
                "assert sys.argv[1:] == ['two words', 'a&b']\n",
                encoding="utf-8",
            )
            result = subprocess.run(
                [sys.executable, "-m", "depbisect", "probe", str(snapshot),
                 "--project", str(project), "--wheelhouse", str(wheels),
                 "--execute", "--json", "--timeout", "120",
                 "--test", str(executable), "check.py", "two words", "a&b"],
                cwd=Path(__file__).resolve().parents[1],
                text=True, capture_output=True, timeout=180, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(json.loads(result.stdout)["status"], "PASS")

    @unittest.skipUnless(sys.platform == "win32", "Windows executable lookup ignores cwd")
    def test_direct_runner_relative_pathlike_and_bytes_executables(self):
        class PathArgument:
            def __init__(self, value):
                self.value = value

            def __fspath__(self):
                return self.value

        with tempfile.TemporaryDirectory(prefix="depbisect direct smoke ") as directory:
            project = Path(directory) / "sample project"
            (project / "nested app").mkdir(parents=True)
            venv.EnvBuilder(with_pip=False).create(project / "test tools")
            for subdir, executable in (
                (None, Path("test tools/Scripts/python.exe")),
                ("nested app", Path("../test tools/Scripts/python.exe")),
            ):
                test_cwd = project / subdir if subdir else project
                (test_cwd / "check.py").write_text(
                    "from pathlib import Path\n"
                    "import sys\n"
                    f"assert Path(sys.executable).samefile({str(executable)!r})\n"
                    "assert sys.argv[1:] == ['two words', 'a&b', '']\n",
                    encoding="utf-8",
                )
                for arg in (executable, os.fsencode(executable),
                            PathArgument(str(executable)), PathArgument(os.fsencode(executable))):
                    with self.subTest(subdir=subdir, executable=arg):
                        runner = Runner({}, project, None, [arg, "check.py", "two words", b"a&b", ""],
                                        120, project_subdir=subdir)
                        result = runner(())
                        self.assertEqual(result, (Outcome.PASS, "test exit 0"))

    def test_probe_with_spaces_and_selected_interpreter(self):
        with tempfile.TemporaryDirectory(prefix="depbisect smoke ") as directory:
            root = Path(directory)
            project = root / "sample project"
            package = project / "nested app"
            wheelhouse = project / "local wheels"
            package.mkdir(parents=True)
            wheelhouse.mkdir()
            snapshot = root / "empty pins.txt"
            snapshot.write_text("", encoding="utf-8")
            original = project / "original.txt"
            original.write_text("original", encoding="utf-8")
            script = package / "check environment.py"
            script.write_text(
                "import os, sys\n"
                "from pathlib import Path\n"
                "assert sys.prefix != sys.base_prefix\n"
                "assert Path(sys.prefix).samefile(os.environ['VIRTUAL_ENV'])\n"
                "assert Path.cwd().name == 'nested app'\n"
                "assert Path('../original.txt').read_text() == 'original'\n"
                "assert not Path('../local wheels').exists()\n"
                "Path('../original.txt').write_text('changed inside the copy')\n",
                encoding="utf-8",
            )
            command = [
                sys.executable, "-m", "depbisect", "probe", str(snapshot),
                "--project", str(project), "--project-subdir", "nested app",
                "--wheelhouse", str(wheelhouse), "--python", sys.executable,
                "--execute", "--json", "--timeout", "120",
                "--test", "python", script.name,
            ]
            result = subprocess.run(
                command,
                cwd=Path(__file__).resolve().parents[1],
                text=True, capture_output=True, timeout=180, check=False,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "PASS")
            self.assertEqual(report["reason_code"], "test_passed")
            self.assertEqual(report["runtime"]["python_version"], platform.python_version())
            self.assertEqual(report["runtime"]["os"], platform.system())
            self.assertEqual(report["runtime"]["index_mode"], "offline")
            self.assertEqual(report["probes"], 1)
            self.assertEqual(original.read_text(encoding="utf-8"), "original")


    def test_missing_test_executable_json(self):
        with tempfile.TemporaryDirectory(prefix="depbisect missing ") as directory:
            root = Path(directory)
            project = root / "project"
            wheelhouse = root / "local wheels"
            project.mkdir()
            wheelhouse.mkdir()
            snapshot = root / "empty pins.txt"
            snapshot.write_text("", encoding="utf-8")
            missing = root / "private missing oracle"
            command = [
                sys.executable, "-m", "depbisect", "probe", str(snapshot),
                "--project", str(project), "--wheelhouse", str(wheelhouse),
                "--execute", "--json", "--timeout", "120",
                "--test", str(missing),
            ]
            result = subprocess.run(
                command, cwd=Path(__file__).resolve().parents[1],
                text=True, capture_output=True, timeout=180, check=False,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            report = json.loads(result.stdout)
            self.assertEqual(report["status"], "UNKNOWN")
            self.assertEqual(report["phase"], "test")
            self.assertEqual(report["reason_code"], "test_command_not_found")
            self.assertEqual(report["reason"], "test command executable not found")
            self.assertNotIn(str(missing), result.stdout + result.stderr)
            self.assertNotIn(missing.name, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
