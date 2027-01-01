import contextlib
from importlib import metadata
from importlib.util import find_spec
import io
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from depbisect import lockfiles
from depbisect.__main__ import main
from depbisect.core import Outcome, read_pins


class CaptureTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def distribution(self, folder, name, version):
        path = self.root / (folder + ".dist-info")
        path.mkdir()
        (path / "METADATA").write_text(f"Name: {name}\nVersion: {version}\n", encoding="utf-8")
        return metadata.Distribution.at(path)

    def test_sorted_pins_round_trip_without_importing_packages(self):
        items = [self.distribution("one", "Zed.Lib", "1.0.0+cpu"),
                 self.distribution("two", "Alpha_Beta", "2!1.0rc1")]
        for order in (items, items[::-1]):
            out = io.StringIO()
            with patch.object(metadata, "distributions", return_value=order), contextlib.redirect_stdout(out):
                self.assertEqual(main(["capture"]), 0)
            self.assertEqual(out.getvalue(), "alpha-beta==2!1.0rc1\nzed-lib==1.0.0+cpu\n")
            path = self.root / "snapshot.txt"
            path.write_text(out.getvalue(), encoding="utf-8")
            self.assertEqual(read_pins(path), {"alpha-beta": "2!1.0rc1", "zed-lib": "1.0.0+cpu"})

    def test_exclude_omits_named_packages_with_normalized_spelling(self):
        items = [self.distribution("one", "Pip", "24.0"),
                 self.distribution("two", "setup_tools", "75.0"),
                 self.distribution("three", "Wheel", "0.45"),
                 self.distribution("four", "Alpha_Beta", "1")]
        # Default capture is unchanged: bootstrap packages are not auto-excluded.
        out = io.StringIO()
        with patch.object(metadata, "distributions", return_value=items), contextlib.redirect_stdout(out):
            self.assertEqual(main(["capture"]), 0)
        self.assertEqual(out.getvalue(),
                         "alpha-beta==1\npip==24.0\nsetup-tools==75.0\nwheel==0.45\n")
        # Mixed spelling and case, a repeated exclusion, and an absent name.
        out = io.StringIO()
        with patch.object(metadata, "distributions", return_value=items), contextlib.redirect_stdout(out):
            self.assertEqual(main(["capture", "--exclude", "PIP", "--exclude", "pip",
                                   "--exclude", "Setup.Tools", "--exclude", "not-installed"]), 0)
        self.assertEqual(out.getvalue(), "alpha-beta==1\nwheel==0.45\n")

    def test_invalid_exclude_name_is_rejected_before_capture(self):
        with patch.object(metadata, "distributions") as discover, \
                contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            main(["capture", "--exclude", "bad name"])
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(out.getvalue(), "")
        discover.assert_not_called()

    def test_bad_metadata_never_writes_a_partial_snapshot(self):
        good = self.distribution("good", "Alpha-Beta", "1")
        for index, (name, version, message) in enumerate([
            ("alpha.beta", "2", "duplicate"), ("", "1", "name"),
            ("bad name", "1", "name"), ("other", "", "version"), ("other", ">=3", "version"),
            ("other", "1 # comment", "version"),
        ]):
            with self.subTest(name=name, version=version):
                items = [good, self.distribution(str(index), name, version)]
                out, err = io.StringIO(), io.StringIO()
                with patch.object(metadata, "distributions", return_value=items), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                        self.assertRaises(SystemExit) as caught:
                    main(["capture"])
                self.assertEqual(caught.exception.code, 2)
                self.assertIn(message, err.getvalue().lower())
                self.assertEqual(out.getvalue(), "")

    def test_unexpected_arguments_do_not_capture(self):
        with patch.object(metadata, "distributions") as discover, \
                contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            main(["capture", "--", "extra"])
        self.assertEqual(caught.exception.code, 2)
        discover.assert_not_called()

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    @unittest.skipUnless(find_spec("depbisect.summary"), "requires the saved-report module from #77")
    def test_summarize_matching_capture_and_export_pins(self):
        lock = Path(__file__).parent / "fixtures" / "good.uv.lock"
        exported = self.root / "exported.txt"
        captured = self.root / "captured.txt"
        report = self.root / "report.json"
        items = [self.distribution("one", "IDNA", "3.10"),
                 self.distribution("two", "certifi", "2025.8.3")]

        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["export-pins", str(lock), "-o", str(exported)]), 0)
        with patch.object(metadata, "distributions", return_value=items), \
                captured.open("w", encoding="utf-8") as out, contextlib.redirect_stdout(out):
            self.assertEqual(main(["capture"]), 0)
        self.assertEqual(captured.read_text(), exported.read_text())

        # Exercise the real report format without installing packages or running a test command.
        with patch("depbisect.__main__.Runner") as runner, \
                report.open("w", encoding="utf-8") as out, contextlib.redirect_stdout(out):
            runner.return_value.return_value = (Outcome.PASS, "baseline")
            main(["bisect", str(exported), str(captured), "--project", str(self.root),
                  "--wheelhouse", str(self.root), "--execute", "--json", "--test", "python"])
        summary = io.StringIO()
        with contextlib.redirect_stdout(summary):
            self.assertEqual(main(["summarize", str(report)]), 0)
        self.assertIn("`NO_CHANGES`", summary.getvalue())

    def test_clean_interpreter(self):
        # A built sdist includes project egg-info, which importlib.metadata
        # legitimately discovers from its working directory. Isolate the
        # module itself to create a genuinely empty distribution environment.
        shutil.copytree(Path(__file__).resolve().parents[1] / "depbisect",
                        self.root / "depbisect")
        command = [sys.executable, "-E", "-S", "-m", "depbisect", "capture"]
        result = subprocess.run(command, cwd=self.root, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "")
        self.distribution("Example-1", "Example", "1")
        result = subprocess.run(command, cwd=self.root, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, "example==1\n")
