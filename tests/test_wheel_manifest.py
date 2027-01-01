import builtins
import contextlib
import hashlib
import io
import json
from pathlib import Path
import socket
import tempfile
import unittest
from unittest.mock import patch
import urllib.request

from depbisect import lockfiles
from depbisect.__main__ import main
from depbisect.lockfiles import Snapshot, read_snapshot
from depbisect.wheelhouse import wheel_manifest

FIXTURES = Path(__file__).parent / "fixtures"
GOOD_UV = FIXTURES / "good.uv.lock"
BAD_UV = FIXTURES / "bad.uv.lock"

CERTIFI_HASH = "f6c12493cfb1b06ba2ff328595af9350c65d6644968e5d3a2ffd78699af217a5"
IDNA_310_HASH = "946d195a0d259cbba61165e88e65941f16e9b36ea6ddb97f00452bae8b1287d3"
IDNA_311_HASH = "771a87f49d9defaf64091e6e6fe9c18d4833f140bd19464795bc32d966ca37ea"


def _make_lock(root_name="app", requires_python=">=3.11", packages=()):
    lines = [
        "version = 1",
        f'requires-python = "{requires_python}"',
        "",
        "[[package]]",
        f'name = "{root_name}"',
        'version = "0.0.0"',
        'source = { virtual = "." }',
        "dependencies = [" + ", ".join(f'{{ name = "{name}" }}' for name, _, _ in packages) + "]",
        "",
    ]
    for name, version, wheels in packages:
        rows = ", ".join(
            f'{{ url = "https://files.pythonhosted.org/packages/{fname}", hash = "sha256:{digest}" }}'
            for fname, digest in wheels
        )
        lines.extend([
            "[[package]]",
            f'name = "{name}"',
            f'version = "{version}"',
            'source = { registry = "https://pypi.org/simple" }',
            f"wheels = [{rows}]",
            "",
        ])
    return "\n".join(lines)


class WheelManifestUnitTests(unittest.TestCase):
    def test_requires_two_supported_uv_locks(self):
        flat = Snapshot({"idna": "3.10"}, "flat")
        uv_no_hashes = Snapshot({"idna": "3.10"}, "uv", root_project="app", requires_python=">=3.11.0")
        uv_valid = Snapshot(
            {"idna": "3.10"},
            "uv",
            root_project="app",
            requires_python=">=3.11.0",
            wheel_hashes={"idna": (("idna-3.10-py3-none-any.whl", "a" * 64),)},
        )
        for bad_pair in ((flat, uv_valid), (uv_valid, flat), (flat, flat), (uv_no_hashes, uv_valid)):
            with self.subTest(bad_pair=bad_pair):
                with self.assertRaisesRegex(ValueError, "wheel manifest requires two supported uv locks"):
                    wheel_manifest(*bad_pair)

    def test_works_without_packaging_dependency(self):
        good = Snapshot(
            {"demo-lib": "1.0"},
            "uv",
            root_project="app",
            requires_python=">=3.11.0",
            wheel_hashes={"demo-lib": (("demo_lib-1.0-py3-none-any.whl", "a" * 64),)},
        )
        bad = Snapshot(
            {"demo-lib": "2.0"},
            "uv",
            root_project="app",
            requires_python=">=3.11.0",
            wheel_hashes={"demo-lib": (("demo_lib-2.0-py3-none-any.whl", "b" * 64),)},
        )
        real_import = builtins.__import__

        def block_packaging(name, *args, **kwargs):
            if name == "packaging" or name.startswith("packaging."):
                raise ImportError("packaging disabled")
            return real_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=block_packaging):
            manifest = wheel_manifest(good, bad)
        self.assertEqual([item["filename"] for item in manifest["artifacts"]], [
            "demo_lib-1.0-py3-none-any.whl",
            "demo_lib-2.0-py3-none-any.whl",
        ])

    def test_rejects_invalid_basenames_and_conflicts_on_synthetic_snapshots(self):
        base_kwargs = {"format": "uv", "root_project": "app", "requires_python": ">=3.11.0"}
        bad_names = (
            "", ".", "..", "sub/pkg-1.0-py3-none-any.whl", "sub\\pkg-1.0-py3-none-any.whl",
            "a..b.whl", "C:pkg-1.0-py3-none-any.whl", "pkg-1.0-py3-none-any.whl:ads",
            "pkg\x00-1.0-py3-none-any.whl", "pkg\n-1.0-py3-none-any.whl",
            "pkg\x1b-1.0-py3-none-any.whl", 123,
        )
        for bad_name in bad_names:
            with self.subTest(bad_name=bad_name):
                bad_snap = Snapshot({"pkg": "1.0"}, wheel_hashes={"pkg": ((bad_name, "a" * 64),)}, **base_kwargs)
                with self.assertRaisesRegex(ValueError, "invalid locked wheel filename"):
                    wheel_manifest(bad_snap, bad_snap)

        for bad_digest in ("", "A" * 64, "g" * 64, "a" * 63, 123):
            with self.subTest(bad_digest=bad_digest):
                bad_snap = Snapshot({"pkg": "1.0"}, wheel_hashes={"pkg": (("ok-1.0-py3-none-any.whl", bad_digest),)}, **base_kwargs)
                with self.assertRaisesRegex(ValueError, "invalid wheel hash metadata"):
                    wheel_manifest(bad_snap, bad_snap)

        empty_entries = Snapshot({"pkg": "1.0"}, wheel_hashes={"pkg": ()}, **base_kwargs)
        with self.assertRaisesRegex(ValueError, "no locked wheel"):
            wheel_manifest(empty_entries, empty_entries)

        bad_tuple = Snapshot({"pkg": "1.0"}, wheel_hashes={"pkg": (("only-one",),)}, **base_kwargs)
        with self.assertRaisesRegex(ValueError, "invalid wheel hash metadata"):
            wheel_manifest(bad_tuple, bad_tuple)

        good = Snapshot({"pkg": "1.0"}, wheel_hashes={"pkg": (("shared-1.0-py3-none-any.whl", "a" * 64),)}, **base_kwargs)
        bad_hash = Snapshot({"pkg": "1.0"}, wheel_hashes={"pkg": (("shared-1.0-py3-none-any.whl", "b" * 64),)}, **base_kwargs)
        with self.assertRaisesRegex(ValueError, "conflicting hashes"):
            wheel_manifest(good, bad_hash)

        bad_version = Snapshot({"pkg": "2.0"}, wheel_hashes={"pkg": (("shared-1.0-py3-none-any.whl", "a" * 64),)}, **base_kwargs)
        with self.assertRaisesRegex(ValueError, "conflicting package or version"):
            wheel_manifest(good, bad_version)

        bad_pkg = Snapshot({"other": "1.0"}, wheel_hashes={"other": (("shared-1.0-py3-none-any.whl", "a" * 64),)}, **base_kwargs)
        with self.assertRaisesRegex(ValueError, "conflicting package or version"):
            wheel_manifest(good, bad_pkg)

        incomplete = Snapshot({"pkg": "1.0", "extra": "2.0"}, wheel_hashes={"pkg": (("shared-1.0-py3-none-any.whl", "a" * 64),)}, **base_kwargs)
        with self.assertRaisesRegex(ValueError, "complete locked wheel metadata"):
            wheel_manifest(good, incomplete)

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_real_uv_fixtures_shared_changed_and_no_urls(self):
        good = read_snapshot(GOOD_UV)
        bad = read_snapshot(BAD_UV)
        manifest = wheel_manifest(good, bad)
        self.assertEqual(
            set(manifest),
            {"note", "root_project", "requires_python", "artifacts"},
        )
        self.assertEqual(
            manifest["note"],
            "Static manifest of locked wheel basenames and SHA-256 digests from supported uv locks; "
            "source URLs are omitted and nothing was downloaded.",
        )
        self.assertEqual(manifest["root_project"], "depbisect-lock-example")
        self.assertEqual(manifest["requires_python"], ">=3.11.0")
        self.assertEqual(
            manifest["artifacts"],
            [
                {
                    "name": "certifi",
                    "version": "2025.8.3",
                    "filename": "certifi-2025.8.3-py3-none-any.whl",
                    "sha256": CERTIFI_HASH,
                    "snapshots": ["good", "bad"],
                },
                {
                    "name": "idna",
                    "version": "3.10",
                    "filename": "idna-3.10-py3-none-any.whl",
                    "sha256": IDNA_310_HASH,
                    "snapshots": ["good"],
                },
                {
                    "name": "idna",
                    "version": "3.11",
                    "filename": "idna-3.11-py3-none-any.whl",
                    "sha256": IDNA_311_HASH,
                    "snapshots": ["bad"],
                },
            ],
        )
        serialized = json.dumps(manifest)
        for forbidden in ("https://", "files.pythonhosted.org", "pypi.org", '"url"'):
            self.assertNotIn(forbidden, serialized)

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_alternative_artifacts_deduplication_and_sorting(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            good_path = root / "good.uv.lock"
            bad_path = root / "bad.uv.lock"
            h_py3 = "1" * 64
            h_py23 = "2" * 64
            h_beta = "3" * 64
            good_path.write_text(
                _make_lock(packages=[
                    ("zeta", "2.0", [("zeta-2.0-py3-none-any.whl", h_py3), ("zeta-2.0-py2.py3-none-any.whl", h_py23),
                                     ("zeta-2.0-py3-none-any.whl", h_py3)]),
                    ("alpha", "1.0", [("alpha-1.0-py3-none-any.whl", h_beta)]),
                ]),
                encoding="utf-8",
            )
            bad_path.write_text(
                _make_lock(packages=[
                    ("zeta", "2.0", [("zeta-2.0-py3-none-any.whl", h_py3)]),
                    ("alpha", "1.0", [("alpha-1.0-py3-none-any.whl", h_beta)]),
                ]),
                encoding="utf-8",
            )
            manifest = wheel_manifest(read_snapshot(good_path), read_snapshot(bad_path))
        self.assertEqual(
            manifest["artifacts"],
            [
                {
                    "name": "alpha",
                    "version": "1.0",
                    "filename": "alpha-1.0-py3-none-any.whl",
                    "sha256": h_beta,
                    "snapshots": ["good", "bad"],
                },
                {
                    "name": "zeta",
                    "version": "2.0",
                    "filename": "zeta-2.0-py2.py3-none-any.whl",
                    "sha256": h_py23,
                    "snapshots": ["good"],
                },
                {
                    "name": "zeta",
                    "version": "2.0",
                    "filename": "zeta-2.0-py3-none-any.whl",
                    "sha256": h_py3,
                    "snapshots": ["good", "bad"],
                },
            ],
        )

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_empty_uv_lock_produces_empty_artifacts(self):
        with tempfile.TemporaryDirectory() as folder:
            empty_lock = Path(folder) / "empty.uv.lock"
            empty_lock.write_text(_make_lock(packages=[]), encoding="utf-8")
            snap = read_snapshot(empty_lock)
        manifest = wheel_manifest(snap, snap)
        self.assertEqual(manifest["artifacts"], [])

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_rejects_mismatching_roots_ranges_and_encoded_path_traversal(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            base = root / "base.uv.lock"
            diff_root = root / "diff_root.uv.lock"
            diff_py = root / "diff_py.uv.lock"
            traversal = root / "traversal.uv.lock"
            colon = root / "colon.uv.lock"
            base.write_text(_make_lock("app-a", ">=3.11", [("demo", "1.0", [("demo-1.0-py3-none-any.whl", "a" * 64)])]), encoding="utf-8")
            diff_root.write_text(_make_lock("app-b", ">=3.11", [("demo", "1.0", [("demo-1.0-py3-none-any.whl", "a" * 64)])]), encoding="utf-8")
            diff_py.write_text(_make_lock("app-a", ">=3.12", [("demo", "1.0", [("demo-1.0-py3-none-any.whl", "a" * 64)])]), encoding="utf-8")
            traversal.write_text(_make_lock("app-a", ">=3.11", [("demo", "1.0", [("..%2Fdemo-1.0-py3-none-any.whl", "a" * 64)])]), encoding="utf-8")
            colon.write_text(_make_lock("app-a", ">=3.11", [("demo", "1.0", [("C%3Ademo-1.0-py3-none-any.whl", "a" * 64)])]), encoding="utf-8")

            base_snap = read_snapshot(base)
            with self.assertRaisesRegex(ValueError, "different virtual project roots"):
                wheel_manifest(base_snap, read_snapshot(diff_root))
            with self.assertRaisesRegex(ValueError, "different requires-python"):
                wheel_manifest(base_snap, read_snapshot(diff_py))
            for bad_path_lock in (traversal, colon):
                with self.subTest(lock=bad_path_lock.name):
                    with self.assertRaisesRegex(ValueError, "invalid locked wheel filename"):
                        wheel_manifest(base_snap, read_snapshot(bad_path_lock))


@unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
class ExportWheelManifestCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def run_cli(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with patch("depbisect.__main__.Runner") as runner, \
             patch("subprocess.Popen", side_effect=AssertionError("static command ran subprocess")), \
             patch("subprocess.run", side_effect=AssertionError("static command ran subprocess")), \
             patch.object(socket, "create_connection", side_effect=AssertionError("static command used network")), \
             patch.object(urllib.request, "urlopen", side_effect=AssertionError("static command used urllib")), \
             contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            try:
                code = main(list(argv))
            except SystemExit as exc:
                code = exc.code
        runner.assert_not_called()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_stdout_json_default_and_inputs_hashes(self):
        code, stdout, stderr = self.run_cli("export-wheel-manifest", str(GOOD_UV), str(BAD_UV))
        self.assertEqual((code, stderr), (0, ""))
        report = json.loads(stdout)
        self.assertEqual(
            report["inputs"],
            {
                "good_sha256": hashlib.sha256(GOOD_UV.read_bytes()).hexdigest(),
                "bad_sha256": hashlib.sha256(BAD_UV.read_bytes()).hexdigest(),
            },
        )
        self.assertEqual(len(report["artifacts"]), 3)
        self.assertNotIn("files.pythonhosted.org", stdout)
        self.assertNotIn("https://", stdout)

    def test_output_file_writes_utf8_trailing_newline_and_prints_summary(self):
        out_path = self.root / "manifest.json"
        code, stdout, stderr = self.run_cli("export-wheel-manifest", str(GOOD_UV), str(BAD_UV), "-o", str(out_path))
        self.assertEqual((code, stderr), (0, ""))
        raw = out_path.read_bytes()
        self.assertTrue(raw.endswith(b"\n"))
        digest = hashlib.sha256(raw).hexdigest()
        self.assertIn(f"Exported 3 wheel artifacts to {out_path}", stdout)
        self.assertIn(f"Manifest SHA-256: {digest}", stdout)

        # Deterministic across runs, and --json alongside --output prints JSON on stdout.
        out_path_2 = self.root / "manifest2.json"
        code2, stdout2, stderr2 = self.run_cli(
            "export-wheel-manifest", str(GOOD_UV), str(BAD_UV), "--output", str(out_path_2), "--json"
        )
        self.assertEqual((code2, stderr2), (0, ""))
        self.assertEqual(out_path_2.read_bytes(), raw)
        self.assertEqual(json.loads(stdout2), json.loads(raw.decode("utf-8")))

    def test_input_format_overrides_and_stdin(self):
        good_txt = self.root / "good.txt"
        bad_txt = self.root / "bad.txt"
        good_txt.write_bytes(GOOD_UV.read_bytes())
        bad_txt.write_bytes(BAD_UV.read_bytes())

        code, stdout, stderr = self.run_cli(
            "export-wheel-manifest", str(good_txt), str(bad_txt), "--input-format", "uv"
        )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(len(json.loads(stdout)["artifacts"]), 3)

        good_bytes = GOOD_UV.read_bytes()
        with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(good_bytes))):
            code, stdout, stderr = self.run_cli(
                "export-wheel-manifest", "-", str(BAD_UV), "--good-format", "uv"
            )
        self.assertEqual((code, stderr), (0, ""))
        self.assertEqual(json.loads(stdout)["inputs"]["good_sha256"], hashlib.sha256(good_bytes).hexdigest())

        bad_bytes = BAD_UV.read_bytes()
        with patch("sys.stdin", io.TextIOWrapper(io.BytesIO(bad_bytes))):
            code, stdout, stderr = self.run_cli(
                "export-wheel-manifest", str(GOOD_UV), "-", "--bad-format", "uv"
            )
        self.assertEqual((code, stderr), (0, ""))
        parsed = json.loads(stdout)
        self.assertEqual(parsed["inputs"]["bad_sha256"], hashlib.sha256(bad_bytes).hexdigest())

    def test_stdin_rejections_do_not_read_stdin(self):
        class NeverRead:
            @property
            def buffer(self):
                raise AssertionError("stdin was opened for invalid arguments")

        for argv in (
            ["export-wheel-manifest", "-", "-", "--input-format", "uv"],
            ["export-wheel-manifest", "-", str(BAD_UV)],
            ["export-wheel-manifest", str(GOOD_UV), "-", "--good-format", "uv"],
        ):
            with self.subTest(argv=argv), patch("sys.stdin", NeverRead()):
                code, stdout, stderr = self.run_cli(*argv, "--json-errors")
                self.assertEqual((code, stderr), (2, ""))
                err = json.loads(stdout)["error"]
                self.assertEqual(err["category"], "usage")

    def test_validates_before_creating_or_checking_output_and_preserves_existing(self):
        flat = self.root / "flat.txt"
        flat.write_text("idna==3.10\n", encoding="utf-8")
        new_target = self.root / "should_not_exist.json"
        existing = self.root / "existing.json"
        existing.write_bytes(b"keep me")

        # Invalid lock input must report snapshot error BEFORE output destination checks.
        for target in (new_target, existing):
            with self.subTest(target=target.name):
                code, stdout, stderr = self.run_cli(
                    "export-wheel-manifest", str(flat), str(BAD_UV), "-o", str(target), "--json-errors"
                )
                self.assertEqual((code, stderr), (2, ""))
                err = json.loads(stdout)["error"]
                self.assertEqual(err["category"], "snapshot")
                self.assertIn("two supported uv locks", err["message"])
        self.assertFalse(new_target.exists())
        self.assertEqual(existing.read_bytes(), b"keep me")

        # Existing target, symlink (including broken), and missing parent return path error.
        code, stdout, stderr = self.run_cli(
            "export-wheel-manifest", str(GOOD_UV), str(BAD_UV), "-o", str(existing), "--json-errors"
        )
        self.assertEqual((code, stderr), (2, ""))
        self.assertEqual(json.loads(stdout)["error"]["category"], "path")
        self.assertEqual(existing.read_bytes(), b"keep me")

        missing_parent = self.root / "missing-dir" / "manifest.json"
        code, stdout, stderr = self.run_cli(
            "export-wheel-manifest", str(GOOD_UV), str(BAD_UV), "-o", str(missing_parent), "--json-errors"
        )
        self.assertEqual((code, stderr), (2, ""))
        self.assertEqual(json.loads(stdout)["error"]["category"], "path")

        broken_link = self.root / "broken.json"
        try:
            broken_link.symlink_to(self.root / "no-such-target")
        except OSError:
            self.skipTest("symlink creation unavailable")
        code, stdout, stderr = self.run_cli(
            "export-wheel-manifest", str(GOOD_UV), str(BAD_UV), "-o", str(broken_link), "--json-errors"
        )
        self.assertEqual((code, stderr), (2, ""))
        self.assertEqual(json.loads(stdout)["error"]["category"], "path")
        self.assertTrue(broken_link.is_symlink())

    def test_json_errors_categories_and_default_stderr(self):
        missing_input = self.root / "missing.uv.lock"
        flat_lock = self.root / "flat.lock"
        flat_lock.write_text("idna==3.10\n", encoding="utf-8")

        cases = [
            ("usage", "unexpected arguments after --", ["export-wheel-manifest", str(GOOD_UV), str(BAD_UV), "--", "-q"]),
            ("path", "missing.uv.lock", ["export-wheel-manifest", str(missing_input), str(BAD_UV)]),
            ("path", "", ["export-wheel-manifest", str(self.root), str(BAD_UV)]),
            ("snapshot", "two supported uv locks", ["export-wheel-manifest", str(flat_lock), str(BAD_UV), "--good-format", "flat"]),
        ]
        for category, snippet, argv in cases:
            with self.subTest(category=category, argv=argv):
                code, stdout, stderr = self.run_cli(argv[0], "--json-errors", *argv[1:])
                self.assertEqual((code, stderr), (2, ""))
                err = json.loads(stdout)["error"]
                self.assertEqual(err["category"], category)
                self.assertEqual(err["exit_code"], 2)
                self.assertIn(snippet, err["message"])

                code_plain, stdout_plain, stderr_plain = self.run_cli(*argv)
                self.assertEqual((code_plain, stdout_plain), (2, ""))
                self.assertIn(err["message"], stderr_plain)

    def test_conflicting_hash_cli_snapshot_error(self):
        good = self.root / "good.uv.lock"
        bad = self.root / "bad.uv.lock"
        good.write_text(
            _make_lock(packages=[("demo", "1.0", [("demo-1.0-py3-none-any.whl", "a" * 64)])]),
            encoding="utf-8",
        )
        bad.write_text(
            _make_lock(packages=[("demo", "1.0", [("demo-1.0-py3-none-any.whl", "b" * 64)])]),
            encoding="utf-8",
        )
        code, stdout, stderr = self.run_cli(
            "export-wheel-manifest", "--json-errors", str(good), str(bad)
        )
        self.assertEqual((code, stderr), (2, ""))
        err = json.loads(stdout)["error"]
        self.assertEqual(err["category"], "snapshot")
        self.assertIn("conflicting hashes for wheel 'demo-1.0-py3-none-any.whl'", err["message"])

    def test_xb_race_preserves_existing_file(self):
        out = self.root / "race.json"
        real_open = Path.open

        def race_open(path_self, mode="r", *args, **kwargs):
            if path_self == out and mode == "xb":
                out.write_bytes(b"raced")
            return real_open(path_self, mode, *args, **kwargs)

        with patch.object(Path, "open", race_open):
            code, stdout, stderr = self.run_cli(
                "export-wheel-manifest", "--json-errors", str(GOOD_UV), str(BAD_UV), "-o", str(out)
            )
        self.assertEqual((code, stderr), (2, ""))
        self.assertEqual(json.loads(stdout)["error"]["category"], "path")
        self.assertEqual(out.read_bytes(), b"raced")


if __name__ == "__main__":
    unittest.main()
