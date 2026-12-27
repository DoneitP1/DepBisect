import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from depbisect.core import Change, Outcome, apply, diff, isolate, read_pins

class Core(unittest.TestCase):
    def test_diff_add_remove_update(self):
        good = {"a":"1","b":"1"}
        bad = {"b":"2","c":"1"}
        changes = diff(good,bad)
        self.assertEqual(apply(good,changes),bad)
        self.assertEqual([c.name for c in changes],["a","b","c"])
        self.assertEqual(good,{"a":"1","b":"1"})
    def test_pins(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/"pins"
            p.write_text("# comment\nFoo_bar==1.2\n")
            self.assertEqual(read_pins(p),{"foo-bar":"1.2"})
            p.write_text("foo==1\nFoo==2")
            with self.assertRaises(ValueError): read_pins(p)
            for invalid in ("foo>=1", "foo==1;sys_platform=='linux'", "-r other.txt", "foo @ file:///tmp/a"):
                p.write_text(invalid)
                with self.assertRaises(ValueError): read_pins(p)

    def test_pins_with_utf8_bom(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "pins"

            p.write_text("\ufeff# comment\nFoo_bar==1.2\n", encoding="utf-8")
            self.assertEqual(read_pins(p), {"foo-bar": "1.2"})

            p.write_text("\ufefffoo==1\nFoo==2\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                read_pins(p)

            p.write_text("\ufeffnot a pin\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                read_pins(p)
    def setUp(self):
        self.changes = tuple(Change(str(i),"1","2") for i in range(8))
    def test_interaction(self):
        def probe(changes):
            return (Outcome.FAIL if {"2","6"} <= {c.name for c in changes} else Outcome.PASS, "test")
        r = isolate(self.changes,probe)
        self.assertEqual(r.status,"FOUND")
        self.assertEqual({c.name for c in r.changes},{"2","6"})
        self.assertTrue(r.one_minimal)
    def test_unknown_is_not_pass(self):
        def probe(changes):
            if not changes: return Outcome.PASS,""
            if len(changes)==8: return Outcome.FAIL,""
            return Outcome.UNKNOWN,""
        r = isolate(self.changes,probe)
        self.assertEqual(r.status,"PARTIAL")
        self.assertFalse(r.one_minimal)
    def test_budget(self):
        r = isolate(self.changes,lambda c:(Outcome.FAIL if c else Outcome.PASS,""),budget=2)
        self.assertEqual(r.status,"PARTIAL")
        self.assertEqual(len(r.trials),2)
    def test_unknown_probe_is_timed(self):
        with patch("depbisect.core.monotonic", side_effect=[10, 11.25]):
            result = isolate(self.changes, lambda c: (Outcome.UNKNOWN, "test command timed out"))
        self.assertEqual(result.trials[0].duration_seconds, 1.25)
    def test_baseline(self):
        r = isolate(self.changes,lambda c:(Outcome.FAIL,""))
        self.assertEqual(r.status,"BASELINE_NOT_PASSING")
    def test_not_reproduced(self):
        r = isolate(self.changes,lambda c:(Outcome.PASS,""))
        self.assertEqual(r.status,"REGRESSION_NOT_REPRODUCED")
    def test_empty(self):
        r = isolate((),lambda c:(Outcome.PASS,""))
        self.assertEqual(r.status,"NO_CHANGES")

if __name__=="__main__": unittest.main()
