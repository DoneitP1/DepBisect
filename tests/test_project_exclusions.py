import contextlib
import io
import json
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.runner import Runner, copy_project


class ProjectExclusions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = self.root / "project"
        self.wheels = self.root / "wheels"
        self.wheels.mkdir()
        for relative in ("assets/generated", "other/generated", "pkg/cache", "pkg/sub", "build"):
            folder = self.project / relative
            folder.mkdir(parents=True)
            (folder / "keep.txt").write_text(relative)
        (self.project / "config.txt").write_text("config")
        self.pins = self.root / "empty.txt"
        self.pins.touch()

    def args(self, mode="probe", *options):
        snapshots = [str(self.pins)] * (2 if mode == "bisect" else 1)
        return [mode, *snapshots, "--project", str(self.project), "--wheelhouse", str(self.wheels),
                "--execute", "--json", *options, "--test", "python", "check.py"]

    def runner(self, **options):
        return Runner({}, self.project, self.wheels, ["python", "check.py"], 10, **options)

    def test_exact_nested_paths_only_and_default_behavior(self):
        default = self.root / "default"
        copy_project(self.project, default)
        self.assertTrue((default / "assets/generated/keep.txt").is_file())
        self.assertTrue((default / "pkg/cache/keep.txt").is_file())
        self.assertFalse((default / "build").exists())
        selected = self.runner(exclude_dirs=("assets/generated", "pkg/cache", "assets/generated"))
        destination = self.root / "selected"
        copy_project(self.project, destination, exclude_dirs=selected.exclude_dirs)
        self.assertFalse((destination / "assets/generated").exists())
        self.assertFalse((destination / "pkg/cache").exists())
        self.assertTrue((destination / "other/generated/keep.txt").is_file())
        self.assertTrue((destination / "pkg/sub/keep.txt").is_file())
        self.assertTrue((destination / "config.txt").is_file())
        self.assertFalse((destination / "build").exists())
        self.assertTrue((self.project / "assets/generated/keep.txt").is_file())

    def test_rejects_root_absolute_traversal_missing_and_files(self):
        for invalid in ("", ".", "..", "../wheels", "assets/../other", "missing",
                        "config.txt", str(self.project / "assets")):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "--exclude-dir"):
                self.runner(exclude_dirs=(invalid,))
        with self.assertRaisesRegex(ValueError, "--project-subdir"):
            self.runner(exclude_dirs=("pkg",), project_subdir="pkg/sub")

    def test_rejects_symlink_alias_and_alias_ancestor(self):
        alias = self.project / "alias"
        try:
            alias.symlink_to(self.project / "assets", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks unavailable")
        outside = self.project / "outside"
        outside.symlink_to(self.wheels, target_is_directory=True)
        for value in ("alias", "alias/generated", "outside"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "symlink or junction"):
                self.runner(exclude_dirs=(value,))
        self.assertTrue((self.project / "assets/generated/keep.txt").is_file())

    def test_excludes_exact_files_only_and_keeps_the_original(self):
        (self.project / "other/config.txt").write_text("other config")
        selected = self.runner(exclude_files=("config.txt", "./assets/generated/keep.txt", "config.txt"))
        destination = self.root / "selected"
        copy_project(self.project, destination, exclude_files=selected.exclude_files)
        self.assertFalse((destination / "config.txt").exists())
        self.assertEqual(list((destination / "assets/generated").iterdir()), [])
        self.assertEqual((destination / "other/config.txt").read_text(), "other config")
        self.assertTrue((destination / "other/generated/keep.txt").is_file())
        self.assertEqual((self.project / "config.txt").read_text(), "config")
        self.assertTrue((self.project / "assets/generated/keep.txt").is_file())
        default = self.root / "default"
        copy_project(self.project, default)
        self.assertTrue((default / "config.txt").is_file())

    def test_rejects_invalid_excluded_files(self):
        (self.wheels / "outside.txt").write_text("outside")
        for invalid in ("", ".", "..", "../wheels/outside.txt", "assets/../config.txt", "missing.txt",
                        "assets", "config.txt/child", "*.txt", str(self.project / "config.txt")):
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "--exclude-file"):
                self.runner(exclude_files=(invalid,))

    def test_rejects_excluded_files_through_symlinks(self):
        try:
            (self.project / "alias.txt").symlink_to(self.project / "config.txt")
            (self.project / "alias").symlink_to(self.project / "assets/generated", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        for value in ("alias.txt", "alias/keep.txt"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "--exclude-file.*symlink"):
                self.runner(exclude_files=(value,))

    def test_never_ignores_a_path_spelled_with_another_case(self):
        # Only a filesystem that ignores case finds these. The selection must
        # then be refused or work, never be accepted and copied anyway.
        for option, value, kept in (("exclude_files", "CONFIG.txt", "config.txt"),
                                    ("exclude_files", "assets/GENERATED/keep.txt", "assets/generated/keep.txt"),
                                    ("exclude_dirs", "assets/GENERATED", "assets/generated")):
            with self.subTest(value=value):
                try:
                    selected = self.runner(**{option: (value,)})
                except ValueError:
                    continue
                with tempfile.TemporaryDirectory() as root:
                    destination = Path(root) / "copy"
                    copy_project(self.project, destination, **{option: getattr(selected, option)})
                    self.assertFalse((destination / kept).exists())

    def test_rejects_directory_reparse_points(self):
        real_lstat = Path.lstat
        junction = self.project / "assets"

        def lstat(path):
            if path == junction:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            return real_lstat(path)

        with patch.object(Path, "lstat", lstat), self.assertRaisesRegex(ValueError, "symlink or junction"):
            self.runner(exclude_dirs=("assets/generated",))

    def test_invalid_cli_inputs_fail_as_path_errors_before_probe(self):
        for mode in ("probe", "bisect"):
            for option, invalid in (("--exclude-dir", "../wheels"), ("--exclude-dir", "missing"),
                                    ("--exclude-dir", "config.txt"), ("--exclude-file", "missing.txt"),
                                    ("--exclude-file", "assets")):
                output = io.StringIO()
                with self.subTest(mode=mode, option=option, invalid=invalid), \
                        patch("depbisect.runner.venv.EnvBuilder.create") as create, \
                        contextlib.redirect_stdout(output), self.assertRaises(SystemExit) as err:
                    main(self.args(mode, option, invalid, "--json-errors"))
                self.assertEqual(err.exception.code, 2)
                self.assertEqual(json.loads(output.getvalue())["error"]["category"], "path")
                create.assert_not_called()

    def test_real_probe_and_bisect_respect_multiple_exclusions_and_subdir(self):
        (self.project / "large.bin").touch()
        (self.project / "pkg/sub/large.bin").touch()
        (self.project / "pkg/check.py").write_text(
            "from pathlib import Path\n"
            "assert not Path('../assets/generated').exists()\n"
            "assert not Path('cache').exists()\n"
            "assert not Path('../large.bin').exists()\n"
            "assert Path('sub/large.bin').is_file()\n"
            "assert Path('../other/generated/keep.txt').read_text() == 'other/generated'\n"
            "assert Path('../config.txt').read_text() == 'config'\n"
        )
        for mode, expected, expected_code in (("probe", "PASS", 0), ("bisect", "NO_CHANGES", 2)):
            output = io.StringIO()
            with self.subTest(mode=mode), contextlib.redirect_stdout(output):
                result = main(self.args(mode, "--project-subdir", "pkg", "--exclude-dir", "assets/generated",
                                        "--exclude-dir", "pkg/cache",
                                        "--exclude-file", "large.bin"))
            self.assertEqual(result, expected_code)
            self.assertEqual(json.loads(output.getvalue())["status"], expected)
        self.assertTrue((self.project / "assets/generated/keep.txt").is_file())
        self.assertTrue((self.project / "pkg/cache/keep.txt").is_file())


if __name__ == "__main__":
    unittest.main()
