import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from depbisect import lockfiles
from depbisect.__main__ import main

FIXTURES = Path(__file__).parent / "fixtures"
GOOD = FIXTURES / "pylock.good.toml"
BAD = FIXTURES / "pylock.bad.toml"


def cli(*args, data=b"", expected=0):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err), patch("sys.stdin", buffer=io.BytesIO(data)):
        try:
            code = main(list(map(str, args)))
        except SystemExit as exc:
            code = exc.code
    if code != expected:
        raise AssertionError((code, out.getvalue(), err.getvalue()))
    return out.getvalue()


class PylockSelection(unittest.TestCase):
    def test_no_auto_detection_or_fallback(self):
        cli("validate", GOOD, expected=2)
        with patch.object(lockfiles, "tomllib", None):
            with self.assertRaisesRegex(ValueError, r"pylock.*Python 3\.11"):
                lockfiles.read_snapshot(GOOD, input_format="pylock")
            self.assertIn("VALID", cli("validate", "-", "--input-format", "flat", data=b"idna==3.10\n"))

    def test_execution_commands_reject_pylock_before_starting(self):
        with patch("depbisect.__main__.Runner", side_effect=AssertionError):
            for command in (("probe", GOOD), ("bisect", GOOD, BAD)):
                out = cli(*command, "--json-errors", "--input-format", "pylock", "--project", FIXTURES,
                          "--wheelhouse", FIXTURES, "--execute", "--test", "python", expected=2)
                self.assertEqual(json.loads(out)["error"]["category"], "usage")


@unittest.skipUnless(lockfiles.tomllib, "pylock requires Python 3.11+")
class Pylock(unittest.TestCase):
    def test_pip_and_uv_projections_are_static(self):
        with (patch("socket.socket", side_effect=AssertionError),
              patch("subprocess.Popen", side_effect=AssertionError),
              patch("depbisect.__main__.Runner", side_effect=AssertionError)):
            raw = BAD.read_bytes().replace(b"\n", b"\r\n")
            report = json.loads(cli("validate", "-", "--input-format", "pylock", "--json", data=raw))
            self.assertEqual(report["snapshot_sha256"], hashlib.sha256(raw).hexdigest())
            self.assertEqual(report["snapshot"], {
                "format": "pylock", "packages": 2, "requires_python": ">=3.12.11",
                "roles": None, "root_project": None,
            })
            changes = json.loads(cli("diff", GOOD, BAD, "--input-format", "pylock", "--json", "--detailed"))
            self.assertEqual(changes, [{"name": "idna", "before": "3.10", "after": "3.11",
                                        "before_role": "unknown", "after_role": "unknown"}])
            mixed = cli("diff", GOOD, FIXTURES / "good.uv.lock", "--good-format", "pylock", "--json")
            self.assertEqual(json.loads(mixed), [])
            cli("diff", GOOD, BAD, "--input-format", "pylock", "--edges", expected=2)
            snap = lockfiles.read_snapshot(GOOD, input_format="pylock")
            self.assertIsNone(snap.wheel_hashes)
            with self.assertRaisesRegex(ValueError, "static"):
                lockfiles.validate_pair(snap, snap, executing=True)

    def test_export_leaves_existing_files_alone(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "pins.txt"
            cli("export-pins", GOOD, "--input-format", "pylock", "-o", output)
            cli("export-pins", BAD, "--input-format", "pylock", "-o", output, expected=2)
            self.assertEqual(output.read_bytes(), b"certifi==2025.8.3\nidna==3.10\n")

    def test_optional_index_and_complete_name_references(self):
        data = b"extras = []\ndependency-groups = []\n" + GOOD.read_bytes().replace(
            b'[[packages]]', b'[[packages]]\nindex = "https://pypi.org/simple/"\ndependencies = [{name = "idna"}]', 1
        )
        cli("validate", "-", "--input-format", "pylock", data=data)

    def test_rejects_incomplete_ambiguous_or_conditional_locks(self):
        good = GOOD.read_text(encoding="utf-8")
        package = good[good.rindex("[[packages]]"):]
        wheel = package[package.index("[[packages.wheels]]"):]
        alternate = wheel.split("sha256 =")[0] + 'sha256 = "' + "0" * 64 + '"'
        cases = [
            good + alternate, good.replace("https://", "http://"),
            good.replace("[[packages.wheels]]", "[[packages.wheels]]\nsize = false"),
            good.replace("[[packages.wheels]]", "[[packages.wheels]]\nupload-time = 2025-01-01T10:20:30"),
            BAD.read_text(encoding="utf-8").replace("sdist = {", 'sdist = {path = "x",'),
            good.replace('"1.0"', '"1.1"'), good.replace('created-by = "pip"', ""),
            'lock-version = "1.0"\ncreated-by = "uv"\npackages = []',
            'environments = ["python_version > \'3.9\'"]\n' + good,
            'requires-python = ">=3.12,<3.11"\n' + good,
            *[f'{key} = ["dev"]\n' + good for key in ("extras", "dependency-groups", "default-groups")],
            good + package, good + package.replace('"idna"', '"IDNA"').replace("3.10", "3.11"),
            good.replace('version = "3.10"', ""), good.replace('version = "3.10"', 'version = "3.*"'),
            good.replace('"3.10"', '"3.11"'), good.replace("files.pythonhosted.org", "example.org"),
            good.replace("sha256 =", "other ="), good[:good.rindex("[[packages.wheels]]")],
            good.replace("[[packages.wheels]]", '[[packages.wheels]]\npath = "local.whl"'),
            good.replace('name = "idna-3.10-py3-none-any.whl"', 'name = "different.whl"'),
        ]
        for field in (
            'marker = "os_name == \'posix\'"', 'index = "https://example.org/simple"',
            'directory = {path = "."}', 'vcs = {type = "git"}', 'archive = {path = "file.zip"}',
            'dependencies = [{name = "idna"}, {name = "IDNA"}]',
            'dependencies = [{name = "missing"}]', 'dependencies = [{name = "idna", version = "3.10"}]',
        ):
            cases.append(good.replace("[[packages]]", f"[[packages]]\n{field}", 1))
        for i, case in enumerate(cases):
            with self.subTest(case=i):
                lockfiles.tomllib.loads(case)  # Valid TOML, rejected by the projection.
                with self.assertRaisesRegex(ValueError, "sample.toml:"):
                    lockfiles._decode_snapshot(case.encode(), Path("sample.toml"), "pylock")

    def test_invalid_bytes_and_toml_dont_echo_contents(self):
        for bad in (b"\xff", b"private-content = [", b'lock-version = "private-content"'):
            out = cli("validate", "-", "--input-format", "pylock", "--json-errors", data=bad, expected=2)
            self.assertEqual(json.loads(out)["error"]["category"], "snapshot")
            self.assertNotIn("private-content", out)

    @unittest.skipUnless(find_spec("packaging"), "wheel inventory requires packaging")
    def test_filename_inventory_cannot_verify_pylock_hashes(self):
        with tempfile.TemporaryDirectory() as directory:
            args = ("check-wheelhouse", GOOD, BAD, "--wheelhouse", directory, "--bad-format", "pylock",
                    "--good-format", "pylock", "--json")
            self.assertEqual(len(json.loads(cli(*args, expected=1))["missing"]), 3)
            cli(*args, "--verify-hashes", expected=2)
