"""Static commands, including those in the README CI recipe, never execute code."""
import contextlib
import io
import os
from pathlib import Path
import re
import shlex
import shutil
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main

try:
    import packaging
except ImportError:
    packaging = None

ROOT = Path(__file__).resolve().parents[1]
PREFIX = ["python", "-m", "depbisect"]
STATIC_COMMANDS = {"validate", "check-wheelhouse", "diff", "summarize"}
# Shell lines in a static block that only record or check an exit status.
SHELL_LINES = {"gate=0", 'test "$gate" -le 1'}

# (arguments, expected exit status)
CASES = (
    ("validate demo/good.txt", 0),
    ("validate invalid.txt", 2),
    ("validate missing.txt", 2),
    ("check-wheelhouse demo/good.txt demo/bad.txt --wheelhouse demo/wheelhouse", 0),
    ("check-wheelhouse demo/good.txt demo/bad.txt --wheelhouse empty", 1),
    ("check-wheelhouse invalid.txt demo/bad.txt --wheelhouse demo/wheelhouse", 2),
    ("check-wheelhouse demo/good.txt demo/bad.txt --wheelhouse missing", 2),
    ("diff demo/good.txt demo/good.txt --fail-on-changes", 0),
    ("diff demo/good.txt demo/bad.txt --fail-on-changes", 1),
    ("diff demo/good.txt invalid.txt --fail-on-changes", 2),
    ("diff demo/good.txt missing.txt --fail-on-changes", 2),
    ("summarize depbisect-artifacts/bisect.json", 0),
    ("summarize invalid.txt", 2),
    ("summarize missing.json", 2),
)


def documented_commands():
    """Return the argument lists from the README blocks marked as static."""
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"<!-- ci-static -->\n```sh\n(.*?)```", readme, re.DOTALL)
    commands = []
    for line in "".join(blocks).splitlines():
        if line in SHELL_LINES:
            continue
        words = shlex.split(line)
        if words[:3] != PREFIX:
            raise AssertionError(f"unexpected line in a static block: {line}")
        end = next((i for i, word in enumerate(words) if word in (">", "||")), len(words))
        commands.append(words[3:end])
    return commands


class StaticContract(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for directory in ("demo/wheelhouse", "depbisect-artifacts", "empty"):
            (root / directory).mkdir(parents=True)
        for name in ("good.txt", "bad.txt"):
            shutil.copy(ROOT / "demo" / name, root / "demo" / name)
            for line in (root / "demo" / name).read_text(encoding="utf-8").splitlines():
                package, version = line.split("==")
                # The inventory reads filenames only, so empty files are enough.
                wheel = f"{package.replace('-', '_')}-{version}-py3-none-any.whl"
                (root / "demo" / "wheelhouse" / wheel).touch()
        shutil.copy(ROOT / "tests" / "fixtures" / "reports" / "bisect-found.json",
                    root / "depbisect-artifacts" / "bisect.json")
        (root / "invalid.txt").write_text("not a pin\n", encoding="utf-8")

        previous = os.getcwd()
        os.chdir(root)
        self.addCleanup(os.chdir, previous)
        self.guards = []
        for target in ("depbisect.__main__.Runner", "subprocess.Popen", "os.system",
                       "socket.socket", "venv.EnvBuilder"):
            patcher = patch(target, side_effect=AssertionError(f"static command used {target}"))
            self.guards.append(patcher.start())
            self.addCleanup(patcher.stop)

    def check(self, argv, expected):
        if argv[0] == "check-wheelhouse" and packaging is None:
            self.skipTest("check-wheelhouse needs packaging")
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                status = main(argv)
            except SystemExit as exc:
                status = exc.code
        self.assertEqual(status, expected)
        for guard in self.guards:
            guard.assert_not_called()

    def test_valid_and_invalid_inputs(self):
        for command, expected in CASES:
            with self.subTest(command=command):
                self.check(command.split(), expected)

    def test_documented_commands(self):
        commands = documented_commands()
        self.assertEqual({argv[0] for argv in commands}, STATIC_COMMANDS)
        for argv in commands:
            with self.subTest(command=" ".join(argv)):
                # The demo snapshots differ, so only the diff gate exits 1.
                self.check(argv, 1 if argv[0] == "diff" else 0)


if __name__ == "__main__":
    unittest.main()
