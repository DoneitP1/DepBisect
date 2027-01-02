import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect import lockfiles
from depbisect.__main__ import main
from depbisect.lockfiles import Snapshot
from depbisect.reports import diff_stats, format_diff_stats

try:
    import packaging.version
except ImportError:
    packaging = None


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


ZERO_STATS = {
    "additions": 0,
    "removals": 0,
    "version_changes": 0,
    "role_only_changes": 0,
    "total": 0,
}


class DiffStats(unittest.TestCase):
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

    def stats_text(self, good, bad, *options, expected_exit=0):
        output = self.compare(good, bad, "--stats", *options, expected_exit=expected_exit)
        lines = output.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(lines[0].startswith("Snapshots: "))
        return lines[1]

    def stats_json(self, good, bad, *options, expected_exit=0):
        return json.loads(self.compare(good, bad, "--stats", "--json", *options,
                                       expected_exit=expected_exit))

    def test_unchanged_snapshots_report_zero_counts(self):
        pins = (".txt", "lib==1\n")
        self.assertEqual(self.stats_text(pins, pins), format_diff_stats(ZERO_STATS))
        self.assertEqual(self.stats_json(pins, pins), ZERO_STATS)
        self.assertEqual(
            self.compare(pins, pins, "--stats", "--fail-on-changes"),
            self.compare(pins, pins, "--stats"),
        )
        self.assertEqual(
            self.stats_json(pins, pins, "--fail-on-changes"),
            ZERO_STATS,
        )

    def test_mixed_flat_changes_count_each_category(self):
        good = (".txt", "keep==1\nold==1\nupgrade==1.0\n")
        bad = (".txt", "keep==1\nnew==2\nupgrade==2.0\n")
        expected = {
            "additions": 1,
            "removals": 1,
            "version_changes": 1,
            "role_only_changes": 0,
            "total": 3,
        }
        self.assertEqual(self.stats_text(good, bad), format_diff_stats(expected))
        self.assertEqual(self.stats_json(good, bad), expected)
        self.assertEqual(self.stats_json(good, bad, "--fail-on-changes", expected_exit=1), expected)

    @unittest.skipUnless(lockfiles.tomllib, "uv lock parsing requires Python 3.11")
    def test_mixed_uv_changes_include_role_only_when_detailed(self):
        good = (".lock", lock(["parent", "old"], [
            ("parent", "1", ["lib_x", "child"]), ("old", "1", []),
            ("lib-x", "2", []), ("child", "1", []),
        ]))
        bad = (".lock", lock(["parent", "LIB.X"], [
            ("parent", "1", ["lib-x", "child", "new"]), ("new", "1", []),
            ("lib-x", "2", []), ("child", "2", []),
        ]))
        without_roles = {
            "additions": 1,
            "removals": 1,
            "version_changes": 1,
            "role_only_changes": 0,
            "total": 3,
        }
        with_roles = {**without_roles, "role_only_changes": 1, "total": 4}
        self.assertEqual(self.stats_json(good, bad), without_roles)
        self.assertEqual(self.stats_text(good, bad, "--detailed"), format_diff_stats(with_roles))
        self.assertEqual(self.stats_json(good, bad, "--detailed"), with_roles)

    def test_empty_snapshots_report_clean_counts(self):
        empty = (".txt", "")
        pins = (".txt", "a==1\nb==2\n")
        self.assertEqual(self.stats_json(empty, empty), ZERO_STATS)
        self.assertEqual(self.stats_text(empty, empty), format_diff_stats(ZERO_STATS))
        additions = {**ZERO_STATS, "additions": 2, "total": 2}
        removals = {**ZERO_STATS, "removals": 2, "total": 2}
        self.assertEqual(self.stats_json(empty, pins), additions)
        self.assertEqual(self.stats_text(empty, pins), format_diff_stats(additions))
        self.assertEqual(self.stats_json(pins, empty), removals)
        self.assertEqual(self.stats_text(pins, empty), format_diff_stats(removals))

    def test_default_output_is_unchanged_without_stats(self):
        good = (".txt", "lib==1\nold==1\n")
        bad = (".txt", "lib==2\nnew==1\n")
        text = (
            "Snapshots: flat (2 packages) -> flat (2 packages)\n"
            "lib: 1 -> 2\n"
            "new: (absent) -> 1\n"
            "old: 1 -> (absent)\n"
        )
        payload = [
            {"name": "lib", "before": "1", "after": "2"},
            {"name": "new", "before": None, "after": "1"},
            {"name": "old", "before": "1", "after": None},
        ]
        self.assertEqual(self.compare(good, bad), text)
        self.assertEqual(self.compare(good, bad, "--json"), json.dumps(payload, indent=2) + "\n")
        self.assertEqual(
            self.compare(good, good),
            "Snapshots: flat (2 packages) -> flat (2 packages)\nNo dependency changes\n",
        )
        self.assertEqual(self.compare(good, good, "--json"), "[]\n")
        self.assertEqual(self.compare(good, bad, "--fail-on-changes", expected_exit=1), text)
        self.assertEqual(
            json.loads(self.compare(good, bad, "--json", "--report-version", "1")),
            {"schema_version": 1, "mode": "diff", "report": payload},
        )

    def test_pep440_equivalent_versions_are_not_counted_without_a_real_change(self):
        good = (".txt", "a==1.0\nb==1.0\n")
        bad = (".txt", "a==1.0.0\nb==2.0\n")
        exact = {
            "additions": 0,
            "removals": 0,
            "version_changes": 2,
            "role_only_changes": 0,
            "total": 2,
        }
        self.assertEqual(self.stats_json(good, bad), exact)
        if packaging is None:
            return
        pep440 = {**exact, "version_changes": 1, "total": 1}
        self.assertEqual(self.stats_json(good, bad, "--pep440"), pep440)
        self.assertEqual(self.stats_text(good, bad, "--pep440"), format_diff_stats(pep440))
        equivalent = (".txt", "a==1.0.0\nb==1.0\n")
        self.assertEqual(self.stats_json(good, equivalent, "--pep440"), ZERO_STATS)
        self.assertEqual(
            self.stats_json(good, equivalent, "--pep440", "--fail-on-changes"),
            ZERO_STATS,
        )

    @unittest.skipUnless(packaging, "requires the pep440 extra")
    def test_pep440_role_only_change_is_not_a_version_change(self):
        old = Snapshot({"lib": "1.0"}, "uv", direct_dependencies=frozenset())
        new = Snapshot({"lib": "1"}, "uv", direct_dependencies=frozenset({"lib"}))
        expected = {**ZERO_STATS, "role_only_changes": 1, "total": 1}
        with tempfile.TemporaryDirectory() as directory:
            paths = [str(Path(directory) / name) for name in ("good.txt", "bad.txt")]
            for path in paths:
                Path(path).write_text("", encoding="utf-8")
            output = io.StringIO()
            with (
                patch("depbisect.__main__.read_snapshot_with_hash", side_effect=[(old, ""), (new, "")]),
                patch("depbisect.__main__.Runner") as runner,
                contextlib.redirect_stdout(output),
            ):
                self.assertEqual(main(["diff", *paths, "--pep440", "--detailed", "--stats", "--json"]), 0)
                runner.assert_not_called()
        self.assertEqual(json.loads(output.getvalue()), expected)

    def test_detailed_flat_pins_do_not_invent_role_only_changes(self):
        good = (".txt", "lib==1\n")
        bad = (".txt", "dep==2\nlib==1\n")
        expected = {**ZERO_STATS, "additions": 1, "total": 1}
        self.assertEqual(self.stats_json(good, bad, "--detailed"), expected)

    def test_stats_cannot_be_combined_with_report_version(self):
        with tempfile.TemporaryDirectory() as directory:
            good = Path(directory) / "good.txt"
            bad = Path(directory) / "bad.txt"
            good.write_text("lib==1\n", encoding="utf-8")
            bad.write_text("lib==2\n", encoding="utf-8")
            args = ["diff", str(good), str(bad), "--stats", "--json", "--report-version", "1"]
            stdout, stderr = io.StringIO(), io.StringIO()
            with (
                patch("depbisect.__main__.Runner") as runner,
                contextlib.redirect_stdout(stdout),
                contextlib.redirect_stderr(stderr),
                self.assertRaises(SystemExit) as raised,
            ):
                main(args)
            self.assertEqual(raised.exception.code, 2)
            self.assertEqual(stdout.getvalue(), "")
            self.assertIn("--stats cannot be combined with --report-version", stderr.getvalue())
            runner.assert_not_called()
            stdout = io.StringIO()
            with (
                patch("depbisect.__main__.Runner") as runner,
                contextlib.redirect_stdout(stdout),
                self.assertRaises(SystemExit) as raised,
            ):
                main([*args, "--json-errors"])
            self.assertEqual(raised.exception.code, 2)
            error = json.loads(stdout.getvalue())["error"]
            self.assertEqual(error["category"], "usage")
            self.assertEqual(error["message"], "--stats cannot be combined with --report-version")
            self.assertEqual(error["exit_code"], 2)
            runner.assert_not_called()

    def test_stats_cannot_be_combined_with_edges(self):
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
            self.compare((".txt", "lib==1\n"), (".txt", "lib==2\n"), "--stats", "--edges")
        self.assertEqual(raised.exception.code, 2)
        self.assertIn("--stats cannot be combined with --edges", stderr.getvalue())

    def test_diff_stats_helper_matches_change_objects(self):
        from depbisect.core import Change, diff
        changes = diff({"gone": "1", "same": "1", "upgrade": "1"},
                       {"new": "1", "same": "1", "upgrade": "2"})
        self.assertEqual(diff_stats(changes), {
            "additions": 1,
            "removals": 1,
            "version_changes": 1,
            "role_only_changes": 0,
            "total": 3,
        })
        self.assertEqual(diff_stats((Change("role", "1", "1"),)), {
            **ZERO_STATS, "role_only_changes": 1, "total": 1,
        })


if __name__ == "__main__":
    unittest.main()
