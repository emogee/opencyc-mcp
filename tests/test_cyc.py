"""Tests for cyc.py, the Python client.  Run from the repo root:  python3 -m unittest -v

Reader/writer tests need nothing. The rest need Cyc running and are skipped
otherwise; they create constants named Zz... and kill them again.
"""
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import cyc  # noqa: E402
from cyc import Assertion, Constant, CycError, Keyword, Opaque, Symbol, Variable  # noqa: E402
from tests.test_cyc_mcp import SKIP  # noqa: E402


class ReaderWriterTests(unittest.TestCase):
    def test_parse_values(self):
        got = cyc.parse('((?X . #$Dog) (?Y #$FooFn 1) "a \\"q\\" \\\\" :TRUE-DEF 3.5 -2 T NIL '
                        'foo #<AS:(#$isa #$A #$B):#$BaseKB> #<(#$InverseBinaryPredicateFn #$genls)>)')
        self.assertEqual(got, [
            (Variable("?X"), Constant("Dog")), [Variable("?Y"), Constant("FooFn"), 1],
            'a "q" \\', Keyword(":TRUE-DEF"), 3.5, -2, True, [], Symbol("FOO"),
            Assertion([Constant("isa"), Constant("A"), Constant("B")], Constant("BaseKB")),
            Opaque("#<(#$InverseBinaryPredicateFn #$genls)>")])

    def test_round_trip(self):
        text = '(#$implies (#$isa ?X #$Dog) (#$comment ?X "say \\"hi\\"" (#$HourOfDayFn 14) 2.5))'
        value, out = cyc.sentence(text)
        self.assertEqual(out, text)
        self.assertEqual(cyc.parse(out), value)
        self.assertEqual(cyc.variables(value), [Variable("?X")])

    def test_quoted_input(self):
        for text in ["'(#$genls #$Dog #$Mammal)", "(quote (#$genls #$Dog #$Mammal))"]:
            self.assertEqual(cyc.sentence(text)[1], "(#$genls #$Dog #$Mammal)")

    def test_code_is_refused(self):
        for bad in ["(halt-cyc-image)", "(#$isa #$Dog (eval 1))", "#$Dog", "()",
                    '(#$isa #$Dog "x") (foo)', "(#$isa #$Foo.Bar #$Dog)", "(#$isa #$Dog",
                    [Constant("isa"), True], [Constant("isa"), Symbol("EVAL")]]:
            with self.assertRaises(CycError, msg=bad):
                cyc.sentence(bad)

    def test_bindings(self):
        b = cyc.parse("((?X . #$Dog) (?Y #$FooFn 1))")
        self.assertEqual(cyc._bindings(b), {"?X": Constant("Dog"),
                                            "?Y": [Constant("FooFn"), 1]})

    def test_term(self):
        self.assertEqual(cyc.term("BaseKB"), "#$BaseKB")
        self.assertEqual(cyc.term("#$BaseKB"), "#$BaseKB")
        self.assertEqual(cyc.term("(#$MtSpace #$BaseKB)"), "(#$MtSpace #$BaseKB)")
        with self.assertRaises(CycError):
            cyc.term("BaseKB) (eval 1")


PRED, COLL = "zzCycPyLikesBones", "ZzCycPyBoneLover"


@SKIP
class LiveTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cleanup()

    @classmethod
    def tearDownClass(cls):
        cls.cleanup()

    @staticmethod
    def cleanup():
        for name in (PRED, COLL):
            if cyc.find_constant(name):
                cyc.kill_constant(name)

    def test_ask(self):
        self.assertIs(cyc.ask("(#$genls #$Dog #$Mammal)", "BaseKB"), True)
        self.assertIs(cyc.ask("'(#$genls #$Dog #$Plant)", "#$BaseKB"), False)
        answers = cyc.ask("(#$genls #$Dog ?X)", "BaseKB")
        self.assertIn({"?X": Constant("CanisGenus")}, answers)
        self.assertTrue(any(isinstance(a["?X"], list) for a in answers))  # NAT values
        self.assertEqual(len(cyc.ask([Constant("isa"), Variable("?D"), Constant("Dog")],
                                     limit=2)), 2)

    def test_why_expands_supports(self):
        answers = cyc.why("(#$genls #$Dog #$Mammal)", "BaseKB")
        self.assertEqual(len(answers), 1)
        support = answers[0].supports[0]
        self.assertEqual(support.module, Keyword(":GENLS"))
        formulas = [a.formula for a in support.expanded]
        self.assertIn([Constant("genls"), Constant("Dog"), Constant("CanisGenus")], formulas)
        self.assertIn("(#$genls #$Eutheria #$Mammal)", cyc.justification_text(answers))
        self.assertEqual(cyc.why("(#$genls #$Dog #$Plant)", "BaseKB"), [])

    def test_unknown_constant_is_reported(self):
        with self.assertRaisesRegex(CycError, "not an existing constant"):
            cyc.ask("(#$genls #$Dog #$NoSuchThingXyzzy)")

    def test_rules_nested_terms_and_queued_asserts(self):
        cyc.create_constant(PRED)
        cyc.assert_fact("(#$isa #$%s #$UnaryPredicate)" % PRED, "BaseKB")
        cyc.assert_fact("(#$arg1Isa #$%s #$Thing)" % PRED, "BaseKB")
        rule = "(#$implies (#$isa ?X #$Dog) (#$%s ?X))" % PRED
        cyc.assert_fact(rule, "BaseKB")
        self.assertTrue(cyc.is_asserted(rule, "BaseKB"))

        q = "(#$%s #$Snoopy)" % PRED
        self.assertIs(cyc.ask(q, rule_depth=0), False)  # no rules allowed
        self.assertIs(cyc.ask(q, rule_depth=1), True)
        supports = cyc.why(q)[0].supports
        self.assertIn(Assertion(cyc.parse(rule), Constant("BaseKB")), supports)

        with self.assertRaisesRegex(CycError, "variables"):
            cyc.assert_fact("(#$%s ?X)" % PRED, "BaseKB")  # open fact, not a rule
        with self.assertRaisesRegex(CycError, "not well formed"):
            cyc.assert_fact("(#$genls #$Dog 42)", "BaseKB")

        # a non-atomic (NAT) argument
        cyc.create_constant(COLL)
        cyc.assert_fact("(#$isa #$%s #$Collection)" % COLL, "BaseKB")
        nat_fact = "(#$genls #$%s (#$CollectionUnionFn (#$TheSet #$Dog #$Cat)))" % COLL
        cyc.assert_fact(nat_fact, "BaseKB")
        self.assertTrue(cyc.is_asserted(nat_fact, "BaseKB"))
        cyc.unassert_fact(nat_fact, "BaseKB")
        self.assertFalse(cyc.is_asserted(nat_fact, "BaseKB"))

        # queued ke-assert: refused for Guest, works as a named cyclist
        comment = '(#$comment #$%s "queued")' % COLL
        saved = cyc.CYCLIST
        try:
            cyc.CYCLIST = ""
            if cyc.parse(cyc.subl("(the-cyclist)")) == Constant("Guest"):
                with self.assertRaisesRegex(CycError, "Guest"):
                    cyc.assert_fact(comment, "BaseKB", queued=True)
            cyc.CYCLIST = "Lenat"
            cyc.assert_fact(comment, "BaseKB", queued=True)
        finally:
            cyc.CYCLIST = saved
        for _ in range(50):
            if cyc.is_asserted(comment, "BaseKB"):
                break
            time.sleep(0.2)
        self.assertTrue(cyc.is_asserted(comment, "BaseKB"))


if __name__ == "__main__":
    unittest.main()
