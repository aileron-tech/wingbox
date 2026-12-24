"""Check event matching against the graph without running source code."""
import unittest

from scripts.execution_log import Executions, Slice


class MerkleReplay(unittest.TestCase):
    def test_cyclic_closure(self):
        """/* REQ-BEH-013: Include edge topology and invocation order, ignoring unrelated units. */"""
        section = Slice("x.ts", 2)
        section.count = 2
        section.parts = {
            "A.run": ["1", "1", "2", "5", "a" * 64, "A.flush"],
            "A.flush": ["3", "1", "4", "5", "b" * 64, "A.run", "%u"],
        }
        calls = ["A.run", "A.flush"]
        units = {"%u": ["c" * 64, "%v"], "%v": ["d" * 64, "%u"]}
        root, nodes = section.root("x", calls, units)
        self.assertEqual(nodes, {*calls, "%u", "%v"})
        self.assertNotEqual(section.root("x", calls[::-1], units)[0], root)
        units["%unused"] = ["e" * 64]
        self.assertEqual(section.root("x", calls, units)[0], root)
        units["%v"].pop()
        self.assertNotEqual(section.root("x", calls, units)[0], root)
        del units["%v"]
        self.assertEqual(section.root("x", calls, units), ("", set()))

    def test_incomplete_index(self):
        """/* REQ-BEH-014: Missing state facts cannot validate a chain or crash replay. */"""
        log = Executions(".")
        digest = "d" * 64
        log._bind(f'(state-file f {digest} 0 "x.ts")\n(state-parts f 2)\n'
                  f'(state-part f A.run 10 5 12 3 {digest})\n(state-part)')
        section = next(iter(log.slices.values()))
        self.assertEqual(section.root("x", ["A.run"], {}), ("", set()))
        self.assertEqual(section.relocate("branch:1:1:true~A.run:2:3", {"A.run"}), "")
        self.assertEqual(section.relocate("branch:1:1:true~A.run:0:2", {"A.run"}), "branch:10:7:true")
