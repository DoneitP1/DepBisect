import hashlib
import io
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from depbisect.__main__ import main

GOOD_LOCK = Path(__file__).parent / "fixtures" / "good.uv.lock"
NORMALIZED = b"a-b==1.0\nidna==3.10\nzope-interface==7.0rc1+local.1\n"
SPELLINGS = {
    "sorted": NORMALIZED,
    "order and names": b"Zope.Interface==7.0rc1+local.1\nIDNA==3.10\nA__b==1.0\n",
    "comments and blanks": b"# pins\n\n  idna==3.10  # why\nzope-interface==7.0rc1+local.1\na-b==1.0\n",
    "BOM": b"\xef\xbb\xbf" + NORMALIZED,
    "CRLF": NORMALIZED.replace(b"\n", b"\r\n"),
    "CR": NORMALIZED.replace(b"\n", b"\r"),
    "no final newline": NORMALIZED.rstrip(b"\n"),
}


def cli(*args, data=b""):
    return subprocess.run([sys.executable, "-m", "depbisect", "normalize", *map(str, args)],
                          input=data, capture_output=True, check=False)


class Normalize(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_every_spelling_gives_the_same_bytes(self):
        for name, data in SPELLINGS.items():
            with self.subTest(name):
                source = self.root / "pins.txt"
                source.write_bytes(data)
                result = cli(source)
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, NORMALIZED, b""))
                self.assertEqual(source.read_bytes(), data)

    def test_stdin_and_a_second_pass(self):
        first = cli("-", data=SPELLINGS["order and names"])
        self.assertEqual(first.stdout, NORMALIZED)
        self.assertEqual(cli("-", data=first.stdout).stdout, NORMALIZED)

    def test_versions_keep_their_spelling(self):
        self.assertEqual(cli("-", data=b"b==1.0.0-RC1\na==v1.0\n").stdout, b"a==v1.0\nb==1.0.0-RC1\n")

    def test_an_empty_snapshot_stays_empty(self):
        result = cli("-", data=b"# nothing pinned\n")
        self.assertEqual((result.returncode, result.stdout), (0, b""))

    def test_writes_a_new_file(self):
        source, target = self.root / "pins.lock", self.root / "out.txt"
        source.write_bytes(SPELLINGS["comments and blanks"])
        output = io.StringIO()
        with patch("subprocess.run", side_effect=AssertionError("executed")), redirect_stdout(output):
            self.assertEqual(main(["normalize", str(source), "-o", str(target)]), 0)
        self.assertEqual(target.read_bytes(), NORMALIZED)
        self.assertIn(hashlib.sha256(NORMALIZED).hexdigest(), output.getvalue())
        self.assertIn("Exported 3 pins", output.getvalue())

    def test_text_only_stdout(self):
        source = self.root / "pins.txt"
        source.write_bytes(SPELLINGS["CRLF"])
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(main(["normalize", str(source)]), 0)
        self.assertEqual(output.getvalue().encode(), NORMALIZED)

    def test_never_overwrites(self):
        source, target = self.root / "pins.txt", self.root / "out.txt"
        source.write_bytes(NORMALIZED)
        target.write_bytes(b"keep")
        for output in (target, source, self.root / "missing" / "out.txt"):
            with self.subTest(output=output.name), redirect_stderr(io.StringIO()), \
                    self.assertRaises(SystemExit) as raised:
                main(["normalize", str(source), "--output", str(output)])
            self.assertEqual(raised.exception.code, 2)
        self.assertEqual(target.read_bytes(), b"keep")
        self.assertEqual(source.read_bytes(), NORMALIZED)

    def test_rejects_bad_input_without_output(self):
        cases = {
            "duplicate": (b"a==1\nA==1\n", b":2: duplicate package a"),
            "duplicate spelling": (b"a-b==1\nA_b==2\n", b":2: duplicate package a-b"),
            "range": (b"a==1\nb>=1\n", b":2: expected an exact name==version pin"),
            "extra": (b"a[x]==1\n", b":1: expected an exact"),
            "version": (b"a==banana\n", b":1: a is not pinned to a valid PEP 440 version"),
            "uv lock": (GOOD_LOCK.read_bytes(), b"expected an exact"),
            "encoding": (b"a==1\n\xff\n", b":2: invalid UTF-8 at byte offset 5"),
        }
        target = self.root / "out.txt"
        for name, (data, message) in cases.items():
            for options in ((), ("-o", target)):
                with self.subTest(name, options=options):
                    result = cli("-", *options, data=data)
                    self.assertEqual((result.returncode, result.stdout), (2, b""))
                    self.assertIn(message, result.stderr)
                    self.assertFalse(target.exists())

    def test_rejects_test_arguments(self):
        result = cli("-", "--", "pytest", data=NORMALIZED)
        self.assertEqual((result.returncode, result.stdout), (2, b""))


if __name__ == "__main__":
    unittest.main()
