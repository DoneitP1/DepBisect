import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect import lockfiles
from depbisect.lockfiles import Snapshot
from depbisect.__main__ import main

UV_LOCK = Path(__file__).parent / "fixtures" / "good.uv.lock"
# idna hangs off certifi instead of the virtual root, so it is transitive.
def transitive_lock():
    lock = UV_LOCK.read_text(encoding="utf-8")
    lock = lock.replace('    { name = "idna" },\n', "")
    lock = lock.replace('    { name = "idna", specifier = "==3.10" },\n', "")
    return lock.replace(
        'version = "2025.8.3"\n', 'version = "2025.8.3"\ndependencies = [{ name = "idna" }]\n'
    )


class Listing(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for target in ("depbisect.__main__.Runner", "subprocess.run", "subprocess.Popen",
                       "socket.socket", "venv.EnvBuilder"):
            patcher = patch(target, side_effect=AssertionError(f"validate used {target}"))
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, content):
        path = self.root / name
        path.write_bytes(content.encode())
        return path

    def valid(self, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(main(["validate", *map(str, args)]), 0)
        return output.getvalue()

    def invalid(self, *args):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), \
                self.assertRaises(SystemExit) as caught:
            main(["validate", *map(str, args)])
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(output.getvalue(), "")
        return errors.getvalue()

    def test_listing_is_off_without_the_flag(self):
        for args in ((UV_LOCK,), (UV_LOCK, "--json"), (self.write("pins.txt", "foo==1\n"),)):
            with self.subTest(args=args):
                text = self.valid(*args)
                self.assertNotIn("foo==1 (", text)
                self.assertNotIn("certifi==2025.8.3 (", text)
                if "--json" in args:
                    self.assertNotIn("packages", json.loads(text))

    @unittest.skipIf(lockfiles.tomllib is None, "uv.lock parsing requires Python 3.11+")
    def test_uv_lock_lists_sorted_roles(self):
        self.assertEqual(self.valid(UV_LOCK, "--list-packages").splitlines()[-2:],
                         ["certifi==2025.8.3 (direct)", "idna==3.10 (direct)"])
        path = self.write("transitive.lock", transitive_lock())
        self.assertEqual(self.valid(path, "--list-packages").splitlines()[-2:],
                         ["certifi==2025.8.3 (direct)", "idna==3.10 (transitive)"])
        report = json.loads(self.valid(path, "--list-packages", "--json"))
        self.assertEqual(report["packages"], [
            {"name": "certifi", "version": "2025.8.3", "role": "direct"},
            {"name": "idna", "version": "3.10", "role": "transitive"},
        ])
        # The existing summary fields stay in place next to the listing.
        self.assertEqual(report["snapshot"]["roles"], {"direct": 1, "transitive": 1})

    @unittest.skipIf(lockfiles.tomllib is None, "uv.lock parsing requires Python 3.11+")
    def test_role_filters(self):
        path = self.write("transitive.lock", transitive_lock())
        self.assertEqual(self.valid(path, "--list-packages", "--role", "direct").splitlines()[-1],
                         "certifi==2025.8.3 (direct)")
        self.assertEqual(self.valid(path, "--list-packages", "--role", "transitive").splitlines()[-1],
                         "idna==3.10 (transitive)")
        both = self.valid(path, "--list-packages", "--role", "direct", "--role", "transitive")
        self.assertEqual(both.splitlines()[-2:],
                         ["certifi==2025.8.3 (direct)", "idna==3.10 (transitive)"])
        # No package of this role is not an error.
        self.assertEqual(self.valid(UV_LOCK, "--list-packages", "--role", "transitive").splitlines()[-1],
                         "Roles: direct=2, transitive=0")
        report = json.loads(self.valid(UV_LOCK, "--list-packages", "--role", "transitive", "--json"))
        self.assertEqual(report["packages"], [])

    def test_flat_snapshots_have_unknown_roles(self):
        path = self.write("pins.txt", "baz==2\nFoo_bar==1\n")
        self.assertEqual(self.valid(path, "--list-packages").splitlines()[-2:],
                         ["baz==2 (unknown)", "foo-bar==1 (unknown)"])
        report = json.loads(self.valid(path, "--list-packages", "--json"))
        self.assertIsNone(report["snapshot"]["roles"])
        self.assertEqual(report["packages"], [
            {"name": "baz", "version": "2", "role": "unknown"},
            {"name": "foo-bar", "version": "1", "role": "unknown"},
        ])
        self.assertEqual(json.loads(self.valid(path, "--list-packages", "--role", "unknown", "--json"))
                         ["packages"], report["packages"])
        self.assertEqual(json.loads(self.valid(path, "--list-packages", "--role", "direct", "--json"))
                         ["packages"], [])

    def test_empty_snapshot_lists_nothing(self):
        empty = self.write("empty.txt", "")
        self.assertEqual(self.valid(empty, "--list-packages"), (
            "Status: VALID | format: flat | packages: 0\n"
            "Roles: unknown (flat snapshots do not record them)\n"
        ))
        self.assertEqual(json.loads(self.valid(empty, "--list-packages", "--json"))["packages"], [])

    def test_invalid_inputs(self):
        path = self.write("pins.txt", "foo==1\n")
        self.assertIn("--role requires --list-packages", self.invalid(path, "--role", "direct"))
        self.assertIn("--role", self.invalid(path, "--list-packages", "--role", "absent"))
        self.assertIn("expected an exact name==version pin",
                      self.invalid(self.write("bad.txt", "foo>=1\n"), "--list-packages"))
        self.assertIn("unexpected test arguments",
                      self.invalid(path, "--list-packages", "--", "-q"))
        self.assertIn("missing.txt",
                      self.invalid(self.root / "missing.txt", "--list-packages", "--json"))

    def test_snapshot_listing_is_sorted(self):
        snapshot = Snapshot({"Zed": "1", "alpha_b": "2", "mid": "3"}, "flat")
        self.assertEqual(snapshot.listing(), (
            ("Zed", "1", "unknown"), ("alpha_b", "2", "unknown"), ("mid", "3", "unknown"),
        ))
        self.assertEqual(snapshot.listing(["direct"]), ())
        with_roles = Snapshot({"parent": "1", "child": "2"}, "uv",
                              direct_dependencies=frozenset({"parent"}))
        self.assertEqual(with_roles.listing(), (
            ("child", "2", "transitive"), ("parent", "1", "direct"),
        ))
        self.assertEqual(with_roles.listing(["direct"]), (("parent", "1", "direct"),))


if __name__ == "__main__":
    unittest.main()
