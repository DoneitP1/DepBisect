import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from depbisect.__main__ import main
from depbisect.lockfiles import Snapshot

try:
    import packaging.version
except ImportError:
    packaging = None


class DiffFilters(unittest.TestCase):
    def compare(self, good, bad, *options, expected_exit=0, snapshots=None):
        with tempfile.TemporaryDirectory() as directory:
            paths = []
            for name, text in zip(("good", "bad"), (good, bad)):
                path = Path(directory) / (name + ".txt")
                path.write_text(text, encoding="utf-8")
                paths.append(str(path))
            output = io.StringIO()
            with contextlib.redirect_stdout(output):
                if snapshots is None:
                    self.assertEqual(main(["diff", *paths, *options]), expected_exit)
                else:
                    with patch("depbisect.__main__.read_snapshot_with_hash",
                               side_effect=[(snapshot, "") for snapshot in snapshots]):
                        self.assertEqual(main(["diff", *paths, *options]), expected_exit)
            return output.getvalue()

    def test_change_kinds_select_added_removed_and_changed(self):
        good = "keep==1\nchanged==1\nremoved==1\n"
        bad = "keep==1\nchanged==2\nadded==1\n"
        everything = self.compare(good, bad)
        self.assertEqual(everything.splitlines()[1:], [
            "added: (absent) -> 1",
            "changed: 1 -> 2",
            "removed: 1 -> (absent)",
        ])
        for kinds, expected in (
            (("added",), ["added: (absent) -> 1"]),
            (("removed",), ["removed: 1 -> (absent)"]),
            (("changed",), ["changed: 1 -> 2"]),
            # Repeated selectors are a union of kinds in the original order.
            (("added", "removed"), ["added: (absent) -> 1", "removed: 1 -> (absent)"]),
        ):
            options = [flag for kind in kinds for flag in ("--change-kind", kind)]
            with self.subTest(kinds=kinds):
                lines = self.compare(good, bad, *options).splitlines()
                self.assertEqual(lines[0], everything.splitlines()[0])
                self.assertEqual(lines[1:], expected)

    def test_package_filter_uses_normalized_names_and_keeps_order(self):
        good = "Lib_X==1\nother_pkg==1\n"
        bad = "lib-x==2\nother-pkg==2\n"
        self.assertEqual(
            json.loads(self.compare(good, bad, "--package", "LIB.X", "--json")),
            [{"name": "lib-x", "before": "1", "after": "2"}],
        )
        self.assertEqual(
            json.loads(self.compare(good, bad, "--package", "OTHER-PKG", "--package", "lib_x", "--json")),
            [
                {"name": "lib-x", "before": "1", "after": "2"},
                {"name": "other-pkg", "before": "1", "after": "2"},
            ],
        )
        self.assertEqual(
            json.loads(self.compare(good, bad, "--json")),
            [
                {"name": "lib-x", "before": "1", "after": "2"},
                {"name": "other-pkg", "before": "1", "after": "2"},
            ],
        )

    def test_package_and_kind_filters_combine(self):
        good = "keep==1\nalpha==1\nbeta==1\n"
        bad = "keep==1\nalpha==2\ngamma==1\n"
        selected = self.compare(good, bad, "--package", "alpha", "--package", "beta",
                                "--change-kind", "changed", "--json")
        self.assertEqual(json.loads(selected), [{"name": "alpha", "before": "1", "after": "2"}])
        self.assertEqual(
            json.loads(self.compare(good, bad, "--package", "beta", "--change-kind", "changed", "--json")),
            [],
        )

    def test_empty_results_keep_message_and_filtered_exit_code(self):
        good = "lib==1\n"
        bad = "lib==2\n"
        filtered = ("--change-kind", "added")
        self.assertEqual(self.compare(good, bad, "--fail-on-changes", expected_exit=1).splitlines()[1],
                         "lib: 1 -> 2")
        self.assertEqual(self.compare(good, bad, *filtered, "--fail-on-changes").splitlines()[1:],
                         ["No dependency changes"])
        self.assertEqual(self.compare(good, bad, *filtered, "--json"), "[]\n")
        report = json.loads(self.compare(good, bad, *filtered, "--json", "--report-version", "1"))
        self.assertEqual(report, {"schema_version": 1, "mode": "diff", "report": []})
        # The unfiltered versioned report still lists the change.
        self.assertEqual(
            json.loads(self.compare(good, bad, "--json", "--report-version", "1"))["report"],
            [{"name": "lib", "before": "1", "after": "2"}],
        )
        # A package that never appears in the diff simply selects nothing.
        self.assertEqual(
            self.compare(good, bad, "--package", "absent-pkg", "--json"),
            "[]\n",
        )

    def test_detailed_role_only_changes_count_as_changed(self):
        before = Snapshot({"lib": "1", "dep": "1"}, "uv", direct_dependencies=frozenset())
        after = Snapshot({"lib": "1", "dep": "2", "new": "1"}, "uv",
                         direct_dependencies=frozenset({"lib"}))
        changes = json.loads(self.compare("", "", "--detailed", "--json",
                                          snapshots=(before, after)))
        self.assertEqual(changes, [
            {"name": "dep", "before": "1", "after": "2",
             "before_role": "transitive", "after_role": "transitive"},
            {"name": "lib", "before": "1", "after": "1",
             "before_role": "transitive", "after_role": "direct"},
            {"name": "new", "before": None, "after": "1",
             "before_role": "absent", "after_role": "transitive"},
        ])
        def filtered(*options):
            return json.loads(self.compare("", "", "--detailed", "--json", *options,
                                          snapshots=(before, after)))

        self.assertEqual([c["name"] for c in filtered("--change-kind", "added")], ["new"])
        self.assertEqual([c["name"] for c in filtered("--change-kind", "changed")], ["dep", "lib"])
        self.assertEqual([c["name"] for c in filtered("--change-kind", "removed")], [])
        self.assertEqual(filtered("--package", "lib"), [changes[1]])
        # Roles stay in the payload, and the text form is unchanged.
        self.assertIn("lib: 1 -> 1 [transitive -> direct]",
                      self.compare("", "", "--detailed", "--package", "lib",
                                   snapshots=(before, after)))

    @unittest.skipUnless(packaging, "requires the pep440 extra")
    def test_pep440_equivalence_is_applied_before_filters(self):
        good = "a==1.0\nb==1\n"
        bad = "a==1.0.0\nb==2\n"
        self.assertEqual([c["name"] for c in json.loads(self.compare(good, bad, "--json"))],
                         ["a", "b"])
        self.assertEqual(
            [c["name"] for c in json.loads(self.compare(good, bad, "--pep440", "--json"))],
            ["b"],
        )
        self.assertEqual(
            [c["name"] for c in json.loads(
                self.compare(good, bad, "--pep440", "--change-kind", "changed", "--json"))],
            ["b"],
        )
        self.assertEqual(self.compare(good, bad, "--pep440", "--package", "a", "--json"), "[]\n")
        self.assertEqual(
            self.compare(good, bad, "--pep440", "--fail-on-changes",
                         "--change-kind", "added", expected_exit=0).splitlines()[1],
            "No dependency changes",
        )

    def test_edges_mode_rejects_filters_and_bad_kinds(self):
        good = "lib==1\n"
        for options, message in (
            (("--edges", "--package", "lib"), "--package"),
            (("--edges", "--change-kind", "changed"), "--change-kind"),
        ):
            with self.subTest(options=options), contextlib.redirect_stderr(io.StringIO()) as error:
                with self.assertRaises(SystemExit) as exc:
                    self.compare(good, good, *options)
                self.assertEqual(exc.exception.code, 2)
                self.assertIn(message, error.getvalue())
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr), self.assertRaises(SystemExit) as exc:
            self.compare(good, good, "--change-kind", "renamed")
        self.assertEqual(exc.exception.code, 2)
        self.assertIn("invalid choice", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
