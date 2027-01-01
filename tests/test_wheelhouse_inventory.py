import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import sys
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.wheelhouse import inventory

try:
    import packaging
except ImportError:
    packaging = None


@unittest.skipUnless(packaging, "wheelhouse inventory uses the optional packaging extra")
class WheelhouseInventoryTests(unittest.TestCase):
    def test_filename_matching_and_invalid_artifacts(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for filename in ("my_package-1.0-py3-none-any.whl", "my_package-2.0-py3-none-any.whl",
                             "my_package-2.0-cp312-cp312-win_amd64.whl", "bad.whl",
                             "other-1.2-xx.whl", "missing-3-py3-none-any.WHL", "archive.tar.gz"):
                (root / filename).touch()
            (root / "fake-1.0-py3-none-any.whl").mkdir()
            result = inventory({"My.Package": "v1.0.0", "missing": "3"}, {"my-package": "2", "missing": "3.0"}, root)
            self.assertEqual([(x["name"], x["snapshots"]) for x in result["missing"]],
                             [("missing", ["good", "bad"])])
            self.assertEqual(len(result["required"]), 3)
            self.assertEqual([len(x["wheels"]) for x in result["required"]], [0, 1, 2])
            self.assertEqual(result["ignored_wheel_filenames"],
                             ["bad.whl", "fake-1.0-py3-none-any.whl", "missing-3-py3-none-any.WHL", "other-1.2-xx.whl"])

    def test_cli_static_no_execution_and_return_codes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            good, bad, wheels = root / "good.txt", root / "bad.txt", root / "wheels"
            good.write_text("demo-lib==1.0\n")
            bad.write_text("demo_lib==2.0\n")
            wheels.mkdir()
            (wheels / "demo_lib-1.0-py3-none-any.whl").touch()
            base = ["check-wheelhouse", str(good), str(bad), "--wheelhouse", str(wheels), "--json"]
            with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(base), 1)
            runner.assert_not_called()
            report = json.loads(output.getvalue())
            self.assertEqual(report["missing"][0]["snapshots"], ["bad"])
            self.assertIn("compatibility", report["note"])
            (wheels / "demo_lib-2.0-py3-none-any.whl").touch()
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main(base), 0)

    def test_single_flat_snapshot_inventory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            snapshot, wheels = root / "flat.txt", root / "wheels"
            wheels.mkdir()
            snapshot.write_text("demo-lib==1.0\nother-lib==2.0\n", encoding="utf-8")
            args = ["check-wheelhouse", str(snapshot), "--wheelhouse", str(wheels), "--json"]
            with patch("depbisect.__main__.Runner") as runner, \
                 patch("subprocess.Popen", side_effect=AssertionError("static command launched a subprocess")), \
                 contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(args), 1)
            runner.assert_not_called()
            report = json.loads(output.getvalue())
            self.assertEqual([entry["name"] for entry in report["required"]], ["demo-lib", "other-lib"])
            self.assertEqual([(entry["name"], entry["snapshots"]) for entry in report["missing"]],
                             [("demo-lib", ["good"]), ("other-lib", ["good"])])
            self.assertIn("compatibility", report["note"])
            (wheels / "demo_lib-1.0-py3-none-any.whl").touch()
            (wheels / "other_lib-2.0-py3-none-any.whl").touch()
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(args), 0)
            self.assertEqual(json.loads(output.getvalue())["missing"], [])

    def test_single_snapshot_empty_inventory_and_text_output(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            empty, snapshot, wheels = root / "empty.txt", root / "flat.txt", root / "wheels"
            wheels.mkdir()
            empty.write_text("# nothing pinned\n", encoding="utf-8")
            snapshot.write_text("demo-lib==1.0\n", encoding="utf-8")
            with contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["check-wheelhouse", str(empty), "--wheelhouse", str(wheels), "--json"]), 0)
            report = json.loads(output.getvalue())
            self.assertEqual((report["required"], report["missing"]), ([], []))
            stream = io.TextIOWrapper(io.BytesIO(b"demo-lib==1.0\n"))
            with patch("sys.stdin", stream), contextlib.redirect_stdout(io.StringIO()) as output:
                self.assertEqual(main(["check-wheelhouse", "-", "--input-format", "flat",
                                       "--wheelhouse", str(wheels)]), 1)
            text = output.getvalue()
            self.assertIn("Required: 1; missing: 1", text)
            self.assertIn("demo-lib==1.0 (good)", text)

    def test_single_snapshot_rejects_bad_format_without_second_snapshot(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            flat, wheels = root / "one.txt", root / "wheels"
            wheels.mkdir()
            flat.write_text("demo-lib==1.0\n", encoding="utf-8")
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
                main(["check-wheelhouse", str(flat), "--wheelhouse", str(wheels), "--bad-format", "flat"])
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("--bad-format requires a second snapshot", err.getvalue())

    def test_stdin_inventory(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            bad = root / "bad.txt"
            bad.write_text("package==1\n")
            (root / "package-1-py3-none-any.whl").touch()
            stream = io.TextIOWrapper(io.BytesIO(b"package==1.0\n"))
            with patch("sys.stdin", stream), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(main(["check-wheelhouse", "-", str(bad), "--input-format", "flat",
                                       "--wheelhouse", folder, "--json"]), 0)
            self.assertEqual(json.loads(out.getvalue())["missing"], [])

    @unittest.skipUnless(__import__("sys").version_info >= (3, 11), "uv TOML support requires 3.11")
    def test_uv_snapshots(self):
        fixture = Path(__file__).parent / "fixtures"
        with tempfile.TemporaryDirectory() as folder:
            wheels = Path(folder)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = main(["check-wheelhouse", str(fixture / "good.uv.lock"),
                             str(fixture / "bad.uv.lock"), "--wheelhouse", folder, "--json"])
            self.assertEqual(code, 1)
            report = json.loads(out.getvalue())
            self.assertTrue(any(entry["name"] == "idna" for entry in report["missing"]))
            self.assertGreater(len(report["missing"]), 1)

    @unittest.skipUnless(__import__("sys").version_info >= (3, 11), "uv TOML support requires 3.11")
    def test_single_uv_snapshot(self):
        fixture = Path(__file__).parent / "fixtures"
        with tempfile.TemporaryDirectory() as folder:
            out = io.StringIO()
            with patch("subprocess.Popen", side_effect=AssertionError("static command launched a subprocess")), \
                 contextlib.redirect_stdout(out):
                code = main(["check-wheelhouse", str(fixture / "good.uv.lock"),
                             "--wheelhouse", folder, "--json"])
            self.assertEqual(code, 1)
            report = json.loads(out.getvalue())
            self.assertGreater(len(report["required"]), 1)
            self.assertEqual(len(report["missing"]), len(report["required"]))
            self.assertTrue(all(entry["snapshots"] == ["good"] for entry in report["missing"]))


@unittest.skipUnless(packaging and sys.version_info >= (3, 11), "uv integrity needs packaging and tomllib")
class WheelhouseIntegrityTests(unittest.TestCase):
    filename = "demo_lib-1.0-py3-none-any.whl"
    alternate = "demo_lib-1.0-1-py2.py3-none-any.whl"

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.wheels = self.root / "wheels"
        self.wheels.mkdir()
        self.good = self.root / "good.uv.lock"
        self.bad = self.root / "bad.uv.lock"
        self.args = ["check-wheelhouse", str(self.good), str(self.bad), "--wheelhouse",
                     str(self.wheels), "--json"]

    def make_lock(self, path, artifacts):
        rows = [f'{{ url = "https://files.pythonhosted.org/packages/{name}", '
                f'hash = "sha256:{hashlib.sha256(data).hexdigest()}" }}' for name, data in artifacts]
        path.write_text('version = 1\nrequires-python = ">=3.11"\n\n'
                        '[[package]]\nname = "root"\nversion = "0.0.0"\n'
                        'source = { virtual = "." }\ndependencies = [{ name = "demo-lib" }]\n\n'
                        '[[package]]\nname = "demo-lib"\nversion = "1.0"\n'
                        'source = { registry = "https://pypi.org/simple" }\n'
                        'wheels = [' + ', '.join(rows) + ']\n', encoding="utf-8")

    def run_inventory(self, *, verify=True, args=None):
        argv = (args or self.args) + (["--verify-hashes"] if verify else [])
        with patch("depbisect.__main__.Runner") as runner, \
             patch("subprocess.Popen", side_effect=AssertionError("static command launched a subprocess")), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            code = main(argv)
        runner.assert_not_called()
        return code, json.loads(out.getvalue())

    def test_default_unchanged_and_opt_in_hashes_only_matching_filenames(self):
        content = b"known synthetic bytes, not a wheel archive"
        # More than one chunk exercises incremental hashing.
        content *= 30000
        for path in (self.good, self.bad):
            self.make_lock(path, [(self.filename, content), (self.alternate, b"other")])
        (self.wheels / self.filename).write_bytes(content)
        unrelated = self.wheels / "other-1.0-py3-none-any.whl"
        unrelated.write_bytes(b"must not be read")
        # Default path does not read wheel bytes and retains its report schema.
        with patch("depbisect.wheelhouse._wheel_sha256", side_effect=AssertionError("unexpected hash")):
            code, baseline = self.run_inventory(verify=False)
        self.assertEqual(code, 0)
        self.assertEqual(set(baseline), {"note", "required", "missing", "ignored_wheel_filenames"})
        from depbisect.wheelhouse import _wheel_sha256
        with patch("depbisect.wheelhouse._wheel_sha256", wraps=_wheel_sha256) as digest:
            code, report = self.run_inventory()
        self.assertEqual(code, 0)
        digest.assert_called_once_with(self.wheels / self.filename)
        self.assertTrue(report["integrity"]["verified"])
        self.assertEqual(report["required"], baseline["required"])
        for check in report["integrity"]["packages"]:
            self.assertEqual(check["status"], "MATCH")
            by_name = {artifact["filename"]: artifact for artifact in check["artifacts"]}
            self.assertEqual(by_name[self.alternate]["status"], "MISSING")
            self.assertNotIn("actual_sha256", by_name[self.alternate])
            self.assertEqual(by_name[self.filename]["actual_sha256"], hashlib.sha256(content).hexdigest())

    def test_missing_locked_filename_despite_equivalent_unlocked_wheel(self):
        for lock in (self.good, self.bad):
            self.make_lock(lock, [(self.filename, b"expected")])
        (self.wheels / "demo_lib-1.0.0-py3-none-any.whl").write_bytes(b"expected")
        with patch("depbisect.wheelhouse._wheel_sha256", side_effect=AssertionError("unlocked wheel hashed")):
            code, report = self.run_inventory()
        self.assertEqual(code, 1)
        self.assertEqual(report["missing"], [])  # filename-only coverage differs
        self.assertFalse(report["integrity"]["verified"])
        self.assertEqual([x["status"] for x in report["integrity"]["packages"]], ["MISSING", "MISSING"])

    def test_tampered_alternate_and_conflicting_lock_hashes(self):
        content = b"actual"
        self.make_lock(self.good, [(self.filename, content), (self.alternate, b"alternate")])
        self.make_lock(self.bad, [(self.filename, b"different expected bytes")])
        (self.wheels / self.filename).write_bytes(content)
        (self.wheels / self.alternate).write_bytes(b"altered alternate")
        code, report = self.run_inventory()
        self.assertEqual(code, 1)
        good, bad = report["integrity"]["packages"]
        self.assertEqual([good["status"], bad["status"]], ["MISMATCH", "MISMATCH"])
        self.assertEqual({a["status"] for a in good["artifacts"]}, {"MATCH", "MISMATCH"})
        self.assertEqual(bad["artifacts"][0]["actual_sha256"], hashlib.sha256(content).hexdigest())
        self.assertFalse(report["integrity"]["verified"])

    def test_two_uv_locks_required_and_stdio_supported(self):
        content = b"expected"
        self.make_lock(self.good, [(self.filename, content)])
        self.make_lock(self.bad, [(self.filename, content)])
        (self.wheels / self.filename).write_bytes(content)
        args = self.args.copy()
        args[1] = "-"
        with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(self.good.read_bytes()))):
            code, _ = self.run_inventory(args=args + ["--good-format", "uv"])
        self.assertEqual(code, 0)
        flat = self.root / "good.txt"
        flat.write_text("demo-lib==1.0\n", encoding="utf-8")
        for bad_path in (self.bad, flat):
            args = ["check-wheelhouse", str(flat), str(bad_path), "--wheelhouse", str(self.wheels), "--verify-hashes"]
            with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
                main(args)
            self.assertEqual(exc.exception.code, 2)
            self.assertIn("requires two supported uv locks", err.getvalue())

    def test_single_snapshot_rejects_verify_hashes(self):
        self.make_lock(self.good, [(self.filename, b"expected")])
        (self.wheels / self.filename).write_bytes(b"expected")
        args = ["check-wheelhouse", str(self.good), "--wheelhouse", str(self.wheels), "--verify-hashes"]
        with contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
            main(args)
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("requires two supported uv locks", err.getvalue())
        with patch("subprocess.Popen", side_effect=AssertionError("static command launched a subprocess")), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(main(args[:-1] + ["--json"]), 0)
        self.assertEqual(json.loads(out.getvalue())["missing"], [])

    def test_missing_all_alternatives_and_text_return_code(self):
        for lock in (self.good, self.bad):
            self.make_lock(lock, [(self.filename, b"expected"), (self.alternate, b"alternate")])
        code, report = self.run_inventory()
        self.assertEqual(code, 1)
        self.assertEqual(len(report["missing"]), 1)
        self.assertFalse(report["integrity"]["verified"])
        for check in report["integrity"]["packages"]:
            self.assertEqual(check["status"], "MISSING")
            self.assertEqual([a["status"] for a in check["artifacts"]], ["MISSING", "MISSING"])
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main(self.args[:-1] + ["--verify-hashes"]), 1)
        self.assertIn("MISSING", output.getvalue())
        self.assertIn(self.filename, output.getvalue())

    def test_hash_input_read_error_is_actionable(self):
        for lock in (self.good, self.bad):
            self.make_lock(lock, [(self.filename, b"expected")])
        (self.wheels / self.filename).write_bytes(b"expected")
        with patch("depbisect.wheelhouse.os.open", side_effect=PermissionError("private path")), \
             contextlib.redirect_stderr(io.StringIO()) as err, self.assertRaises(SystemExit) as exc:
            main(self.args + ["--verify-hashes"])
        self.assertEqual(exc.exception.code, 2)
        self.assertIn(self.filename, err.getvalue())
        self.assertNotIn("private path", err.getvalue())
        self.assertNotIn(str(self.root), err.getvalue())

    @unittest.skipUnless(hasattr(os, "mkfifo") and hasattr(os, "O_NONBLOCK"), "requires POSIX FIFO support")
    def test_non_regular_opened_descriptor_is_rejected(self):
        from depbisect.wheelhouse import _wheel_sha256
        path = self.wheels / self.filename
        os.mkfifo(path)
        with self.assertRaisesRegex(OSError, "could not hash local wheel"):
            _wheel_sha256(path)

    def test_regular_file_symlink(self):
        data = b"synthetic"
        for lock in (self.good, self.bad):
            self.make_lock(lock, [(self.filename, data)])
        target = self.root / "trusted-synthetic-wheel-bytes"
        target.write_bytes(data)
        try:
            (self.wheels / self.filename).symlink_to(target)
        except OSError:
            self.skipTest("symlink creation unavailable")
        code, report = self.run_inventory()
        self.assertEqual(code, 0)
        self.assertTrue(report["integrity"]["verified"])
