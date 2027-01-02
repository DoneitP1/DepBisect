import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect import lockfiles
from depbisect.__main__ import main


def uv_lock(roots, graph):
    """A synthetic uv lock: no installed packages or downloaded artifacts."""
    def edges(names):
        return ", ".join(f'{{ name = "{name}" }}' for name in names)

    text = f'''version = 1
requires-python = ">=3.11"
[[package]]
name = "app"
version = "1"
source = {{ virtual = "." }}
dependencies = [{edges(roots)}]
'''
    for name, dependencies in graph:
        text += f'''
[[package]]
name = "{name}"
version = "1"
source = {{ registry = "https://pypi.org/simple" }}
dependencies = [{edges(dependencies)}]
wheels = [{{ url = "https://files.pythonhosted.org/{name.replace('-', '_')}-1-py3-none-any.whl", hash = "sha256:{'0' * 64}" }}]
'''
    return text


@unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
class ExplainJsonTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "uv.lock"

    def run_explain(self, text, target, *flags):
        self.path.write_text(text, encoding="utf-8")
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            patch("depbisect.__main__.Runner") as runner,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            try:
                code = main(["explain", str(self.path), target, *flags])
            except SystemExit as exc:
                code = exc.code
            runner.assert_not_called()
        return code, stdout.getvalue(), stderr.getvalue()

    def assert_paths(self, text, target, normalized, expected):
        status, output, error = self.run_explain(text, target, "--json")
        self.assertEqual((status, error), (0, ""))
        self.assertEqual(json.loads(output), {
            "target": normalized,
            "root": "app",
            "paths": expected,
        })
        self.assertEqual(
            self.run_explain(text, target),
            (0, "".join(" -> ".join(path) + "\n" for path in expected), ""),
        )

    def test_direct_dependency_and_normalized_target(self):
        text = uv_lock(["lib-x"], [("lib-x", [])])
        self.assert_paths(text, "Lib.X", "lib-x", [["app", "lib-x"]])

    def test_diamond_order_is_deterministic(self):
        roots = ["branch-b", "branch-a"]
        packages = [("branch-b", ["lib-x"]), ("lib-x", []), ("branch-a", ["lib-x"])]
        expected = [["app", "branch-a", "lib-x"], ["app", "branch-b", "lib-x"]]
        for text in (uv_lock(roots, packages), uv_lock(roots[::-1], packages[::-1])):
            with self.subTest(text=text):
                self.assert_paths(text, "lib_x", "lib-x", expected)

    def test_cycle_does_not_repeat_a_parent_or_expand_the_target(self):
        text = uv_lock(["a"], [("a", ["b"]), ("b", ["a", "lib"]), ("lib", ["a"])])
        self.assert_paths(text, "lib", "lib", [["app", "a", "b", "lib"]])

    def test_errors_are_the_same_as_text(self):
        for text, message in [
            (uv_lock(["one"], [("one", [])]), "missing is not a dependency"),
            (uv_lock(["missing"], []), "dependency closure is incomplete"),
        ]:
            with self.subTest(message=message):
                default = self.run_explain(text, "missing")
                self.assertEqual(default[:2], (2, ""))
                self.assertIn(message, default[2])
                self.assertEqual(self.run_explain(text, "missing", "--json"), default)


if __name__ == "__main__":
    unittest.main()
