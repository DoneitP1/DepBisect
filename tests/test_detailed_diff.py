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


@unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
class ExplainTests(unittest.TestCase):
    def explain(self, text, package, *options):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "uv.lock"
            path.write_text(text, encoding="utf-8")
            output = io.StringIO()
            with (
                patch("depbisect.__main__.Runner") as runner,
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(main(["explain", str(path), package, *options]), 0)
                runner.assert_not_called()
            return output.getvalue().splitlines()

    def explain_json(self, text, package):
        return json.loads("\n".join(self.explain(text, package, "--json")))

    def test_direct_and_transitive_paths_with_cycles(self):
        packages = [
            ("z", "1", ["shared", "lib-x"]),
            ("a", "1", ["shared"]),
            ("shared", "1", ["a", "LIB_X"]),
            ("lib-x", "1", ["child"]),
            ("child", "1", ["lib-x"]),
        ]
        roots = ["z", "lib-x", "a"]
        expected = ["app -> lib-x", "app -> z -> lib-x", "app -> a -> shared -> lib-x"]
        text = lock(roots, packages)
        reordered = lock(roots[::-1], packages[::-1])
        self.assertEqual(self.explain(text, "Lib.X"), expected)
        self.assertEqual(self.explain(reordered, "lib-x"), expected)
        self.assertEqual(self.explain(text, "child"), ["app -> lib-x -> child"])

    def test_json_normalizes_the_target_and_orders_parent_paths(self):
        packages = [
            ("z", "1", ["shared", "lib-x"]),
            ("a", "1", ["shared"]),
            ("shared", "1", ["a", "LIB_X"]),
            ("lib-x", "1", ["child"]),
            ("child", "1", ["lib-x"]),
        ]
        roots = ["z", "lib-x", "a"]
        text = lock(roots, packages)
        reordered = lock(roots[::-1], packages[::-1])
        expected = {
            "target": "lib-x",
            "root": "app",
            "paths": [
                ["app", "lib-x"],
                ["app", "z", "lib-x"],
                ["app", "a", "shared", "lib-x"],
            ],
        }
        for source, package in ((text, "Lib.X"), (reordered, "lib-x")):
            with self.subTest(package=package):
                self.assertEqual(self.explain_json(source, package), expected)
        self.assertEqual(self.explain_json(text, "child")["paths"], [["app", "lib-x", "child"]])

    def test_json_reports_direct_and_diamond_paths_once_per_parent(self):
        text = lock(["b", "c"], [
            ("b", "1", ["d", "target"]),
            ("c", "1", ["d"]),
            ("d", "1", ["target"]),
            ("target", "1", []),
        ])
        direct = lock(["target"], [("target", "1", [])])
        self.assertEqual(self.explain_json(direct, "target"), {
            "target": "target",
            "root": "app",
            "paths": [["app", "target"]],
        })
        self.assertEqual(self.explain_json(text, "target"), {
            "target": "target",
            "root": "app",
            "paths": [["app", "b", "target"], ["app", "b", "d", "target"]],
        })

    def test_json_keeps_error_behavior_for_missing_dependencies(self):
        for text, message in [
            (lock(["one"], [("one", "1", [])]), "missing is not a dependency"),
            (lock(["missing"], []), "dependency closure is incomplete"),
        ]:
            for options in ([], ["--json"]):
                with self.subTest(options=options), contextlib.redirect_stderr(io.StringIO()) as error:
                    with self.assertRaises(SystemExit) as exc:
                        self.explain(text, "missing", *options)
                    self.assertEqual(exc.exception.code, 2)
                    self.assertIn(message, error.getvalue())

    def test_absent_package_and_invalid_lock(self):
        for text, message in [
            (lock(["one"], [("one", "1", [])]), "missing is not a dependency"),
            (lock(["missing"], []), "dependency closure is incomplete"),
        ]:
            error = io.StringIO()
            with (
                self.assertRaises(SystemExit) as exc,
                contextlib.redirect_stderr(error),
            ):
                self.explain(text, "missing")
            self.assertEqual(exc.exception.code, 2)
            self.assertIn(message, error.getvalue())


class DetailedDiff(unittest.TestCase):
    def compare(self, good, bad, *options, expected_exit=0):
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for name, (suffix, text) in zip(("good", "bad"), (good, bad)):
                path = Path(directory) / (name + suffix)
                path.write_text(text, encoding="utf-8")
                paths.append(str(path))
            output = io.StringIO()
            with patch("depbisect.__main__.Runner") as runner, contextlib.redirect_stdout(output):
                self.assertEqual(main(["diff", *paths, *options]), expected_exit)
                runner.assert_not_called()
            return output.getvalue()

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_edges_detect_reparenting_inside_a_cycle_with_identical_pins_and_roles(self):
        old = (".lock", lock(["a", "b"], [
            ("a", "1", ["Lib.X"]), ("b", "1", []), ("lib-x", "1", ["a"]),
        ]))
        new = (".lock", lock(["b", "a"], [
            ("lib-x", "1", ["a"]), ("b", "1", ["LIB_X"]), ("a", "1", []),
        ]))
        self.assertEqual(json.loads(self.compare(old, new, "--detailed", "--json")), [])
        edges = [
            {"parent": "a", "child": "lib-x", "change": "removed"},
            {"parent": "b", "child": "lib-x", "change": "added"},
        ]
        args = ("--edges", "--fail-on-changes")
        out = self.compare(old, new, *args, "--json", expected_exit=1)
        self.assertEqual(json.loads(out), edges)
        text = self.compare(old, new, *args, expected_exit=1)
        self.assertEqual(text.splitlines()[-2:], ["- a -> lib-x", "+ b -> lib-x"])
        versioned = self.compare(old, new, "--edges", "--json", "--report-version", "1")
        self.assertEqual(json.loads(versioned)["report"], edges)

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_edges_include_the_root_and_ignore_order_case_and_versions(self):
        base = (".lock", lock(["p"], [("p", "1", ["lib-x"]), ("lib-x", "2", [])]))
        same = (".lock", lock(["P"], [("lib-x", "2", []), ("p", "3", ["LIB_X"])]))
        direct = (".lock", lock(["p", "lib-x"], [("p", "1", []), ("lib-x", "2", [])]))
        self.assertEqual(self.compare(base, same, "--edges", "--fail-on-changes", "--json"), "[]\n")
        self.assertIn("No dependency edge changes", self.compare(base, base, "--edges"))
        self.assertEqual(json.loads(self.compare(base, direct, "--edges", "--json")), [
            {"parent": "app", "child": "lib-x", "change": "added"},
            {"parent": "p", "child": "lib-x", "change": "removed"},
        ])
        flat = (".txt", "p==1\nlib-x==2\n")
        invalid = (".lock", lock(["missing"], []))
        for left, right in ((flat, base), (base, flat), (base, invalid)):
            with self.subTest(left=left), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as exc:
                    self.compare(left, right, "--edges")
                self.assertEqual(exc.exception.code, 2)

    def test_edges_require_graphs_and_reject_version_options(self):
        flat = (".txt", "p==1\n")
        for flags, message in (([], "two uv locks"), (["--detailed"], "--detailed"), (["--pep440"], "--pep440")):
            with self.subTest(flags=flags), contextlib.redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as exc:
                    self.compare(flat, flat, "--edges", *flags)
                self.assertEqual(exc.exception.code, 2)
                self.assertIn(message, error.getvalue())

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
        self.assertEqual(json.loads(self.compare(good, bad, "--detailed", "--json")), [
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

    def test_fail_on_changes_preserves_output_for_flat_pins(self):
        good = (".txt", "lib==1\n")
        changed = (".txt", "lib==2\n")
        for output_options in ((), ("--json",)):
            for bad, code in ((good, 0), (changed, 1)):
                with self.subTest(bad=bad, options=output_options):
                    baseline = self.compare(good, bad, *output_options)
                    actual = self.compare(
                        good, bad, "--fail-on-changes", *output_options,
                        expected_exit=code,
                    )
                    self.assertEqual(actual, baseline)

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_fail_on_changes_detects_role_only_changes_when_detailed(self):
        packages = [("parent", "1", ["child"]), ("child", "1", [])]
        good = (".lock", lock(["parent"], packages))
        bad = (".lock", lock(["parent", "child"], packages))
        self.assertEqual(json.loads(self.compare(good, bad, "--fail-on-changes", "--json")), [])
        baseline = self.compare(good, bad, "--detailed", "--json")
        self.assertEqual(
            self.compare(
                good, bad, "--detailed", "--fail-on-changes", "--json",
                expected_exit=1,
            ),
            baseline,
        )
        self.assertEqual(json.loads(baseline), [
            {"name": "child", "before": "1", "after": "1",
             "before_role": "transitive", "after_role": "direct"},
        ])

    def test_fail_on_changes_invalid_input_still_exits_two(self):
        good = (".txt", "lib==1\n")
        bad = (".txt", "lib>=2\n")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            self.compare(good, bad, "--fail-on-changes")
        self.assertEqual(raised.exception.code, 2)
        self.assertNotIn("unrecognized arguments", stderr.getvalue())
        self.assertIn("expected an exact name==version pin", stderr.getvalue())

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_mixed_formats_do_not_invent_role_changes(self):
        good = (".txt", "parent==1\nchild==1\n")
        bad = (".lock", lock(["parent"], [("parent", "1", ["child"]), ("child", "2", [])]))
        self.assertEqual(json.loads(self.compare(good, bad, "--detailed", "--json")), [
            {"name": "child", "before": "1", "after": "2",
             "before_role": "unknown", "after_role": "transitive"},
        ])

    def test_diff_overrides_both_sides_without_uv(self):
        output = self.compare((".lock", "lib==1\n"), (".lock", "lib==2\n"),
                              "--good-format", "flat", "--bad-format", "flat",
                              "--input-format", "uv", "--json")
        self.assertEqual(json.loads(output), [{"name": "lib", "before": "1", "after": "2"}])

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_diff_selects_parsers_independently_for_two_lock_files(self):
        flat = (".lock", "lib==1\n")
        uv = (".lock", lock(["lib"], [("lib", "2", [])]))
        self.assertIn("lib: 1 -> 2 [unknown -> direct]",
                      self.compare(flat, uv, "--good-format", "flat", "--detailed"))
        self.assertIn("lib: 2 -> 1 [direct -> unknown]",
                      self.compare(uv, flat, "--input-format", "flat", "--good-format", "auto",
                                   "--detailed"))
        self.assertEqual(json.loads(self.compare(uv, flat, "--bad-format", "flat", "--json")),
                         [{"name": "lib", "before": "2", "after": "1"}])

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_diff_invalid_override_does_not_retry_the_shared_parser(self):
        flat = (".txt", "lib==1\n")
        uv = (".lock", lock(["lib"], [("lib", "2", [])]))
        for flag, fmt, message in (
            ("--good-format", "uv", "invalid uv TOML"),
            ("--bad-format", "flat", "expected an exact"),
        ):
            with self.subTest(flag=flag), contextlib.redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as exc:
                    self.compare(flat, uv, flag, fmt)
                self.assertEqual(exc.exception.code, 2)
                self.assertIn(message, error.getvalue())
