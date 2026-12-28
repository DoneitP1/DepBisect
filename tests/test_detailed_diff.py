import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect import lockfiles
from depbisect.__main__ import main


def lock(roots, packages):
    """Build a synthetic uv lock with no real artifacts."""
    def edges(names):
        return ", ".join(f'{{ name = "{name}" }}' for name in names)

    text = f"""version = 1
requires-python = ">=3.11"
[[package]]
name = "app"
version = "1"
source = {{ virtual = "." }}
dependencies = [{edges(roots)}]
"""
    for name, version, dependencies in packages:
        text += f"""
[[package]]
name = "{name}"
version = "{version}"
source = {{ registry = "https://pypi.org/simple" }}
dependencies = [{edges(dependencies)}]
wheels = [{{ url = "https://files.pythonhosted.org/{name}-{version}-py3-none-any.whl", hash = "sha256:{'0' * 64}" }}]
"""
    return text


class DetailedDiff(unittest.TestCase):
    def compare(self, good, bad, *options):
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for name, (suffix, text) in zip(("good", "bad"), (good, bad)):
                path = Path(directory) / (name + suffix)
                path.write_text(text, encoding="utf-8")
                paths.append(str(path))
            output = io.StringIO()
            with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(output):
                self.assertEqual(main(["diff", *paths, *options]), 0)
                runner.assert_not_called()
            return output.getvalue()

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_promotion_and_version_changes(self):
        good = (".lock", lock(["parent", "old"], [
            ("parent", "1", ["lib_x", "child"]), ("old", "1", []),
            ("lib-x", "2", []), ("child", "1", []),
        ]))
        bad = (".lock", lock(["parent", "LIB.X"], [
            ("parent", "1", ["lib-x", "child", "new"]), ("new", "1", []),
            ("lib-x", "2", []), ("child", "2", []),
        ]))
        changes = [
            {"name": "child", "before": "1", "after": "2"},
            {"name": "new", "before": None, "after": "1"},
            {"name": "old", "before": "1", "after": None},
        ]
        self.assertEqual(self.compare(good, bad, "--json"), json.dumps(changes, indent=2) + "\n")
        detailed = json.loads(self.compare(good, bad, "--detailed", "--json"))
        versioned = self.compare(good, bad, "--detailed", "--json", "--report-version", "1")
        self.assertEqual(json.loads(versioned), {"report_version": 1, "mode": "diff", "payload": detailed})
        self.assertEqual(detailed, [
            dict(changes[0], before_role="transitive", after_role="transitive"),
            {"name": "lib-x", "before": "2", "after": "2",
             "before_role": "transitive", "after_role": "direct"},
            dict(changes[1], before_role="absent", after_role="transitive"),
            dict(changes[2], before_role="direct", after_role="absent"),
        ])
        self.assertIn("lib-x: 2 -> 2 [direct -> transitive]", self.compare(bad, good, "--detailed"))

    def test_flat_pins_have_unknown_roles(self):
        good = (".txt", "lib==1\n")
        bad = (".txt", "dep==2\nlib==1\n")
        self.assertEqual(json.loads(self.compare(good, bad, "--detailed", "--json")), [
            {"name": "dep", "before": None, "after": "2",
             "before_role": "absent", "after_role": "unknown"},
        ])

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_mixed_formats_do_not_invent_role_changes(self):
        good = (".txt", "parent==1\nchild==1\n")
        bad = (".lock", lock(["parent"], [("parent", "1", ["child"]), ("child", "2", [])]))
        self.assertEqual(json.loads(self.compare(good, bad, "--detailed", "--json")), [
            {"name": "child", "before": "1", "after": "2",
             "before_role": "unknown", "after_role": "transitive"},
        ])
