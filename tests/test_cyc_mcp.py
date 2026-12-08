"""Tests for cyc_mcp.py.  Run from the repo root:  python3 -m unittest -v

Unit tests need nothing. Integration tests talk to the MCP server over stdio
and need Cyc running (scripts/start-cyc.sh); they are skipped otherwise.
"""
import json
import os
import socket
import subprocess
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
import cyc_mcp  # noqa: E402


def cyc_up():
    try:
        socket.create_connection((cyc_mcp.CYC_HOST, cyc_mcp.CYC_PORT), timeout=2).close()
        return True
    except OSError:
        return False


class UnitTests(unittest.TestCase):
    def test_response_complete(self):
        self.assertTrue(cyc_mcp.response_complete("200 (#$A #$B)\n"))
        self.assertFalse(cyc_mcp.response_complete("200 (#$A"))
        self.assertFalse(cyc_mcp.response_complete('500 "line one\n'))
        self.assertTrue(cyc_mcp.response_complete('500 "line one\nline two"\n'))
        self.assertTrue(cyc_mcp.response_complete('200 "a \\" quote ( paren"\n'))

    def test_names_reject_code(self):
        for bad in ["Dog) (halt-cyc-image", 'Dog"', "Dog Cat", "(eval 1)", "", "#$", "a.b"]:
            with self.assertRaises(cyc_mcp.CycError, msg=bad):
                cyc_mcp.check_name(bad, "x")
        self.assertEqual(cyc_mcp.check_name("#$Dog", "x"), "Dog")

    def test_variables_and_numbers(self):
        self.assertEqual(cyc_mcp.query_arg("?x", 0), "?X")
        self.assertEqual(cyc_mcp.query_arg(42, 0), "42")
        for bad in ["?X)", "? X", True]:
            with self.assertRaises(cyc_mcp.CycError):
                cyc_mcp.query_arg(bad, 0)

    def test_string_literals_are_escaped(self):
        self.assertEqual(cyc_mcp.fact_arg({"string": 'say "hi" \\ ok'}, 0),
                         '"say \\"hi\\" \\\\ ok"')
        for bad in [{"code": "(halt-cyc-image)"}, {"string": 5}, True, []]:
            with self.assertRaises(cyc_mcp.CycError, msg=bad):
                cyc_mcp.fact_arg(bad, 0)

    def test_error_message_drops_stack_and_repeats(self):
        body = '"Term 42 bad\nin mt #$BaseKB.\nTerm 42 bad\nin mt #$BaseKB. java.lang.Exception at x\n\tat y"'
        self.assertEqual(cyc_mcp.error_message(body), "Term 42 bad\nin mt #$BaseKB.")

    def test_protocol_without_cyc(self):
        r = cyc_mcp.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                            "params": {"protocolVersion": "2025-06-18"}})
        self.assertEqual(r["result"]["protocolVersion"], "2025-06-18")
        self.assertIsNone(cyc_mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        r = cyc_mcp.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {t["name"] for t in r["result"]["tools"]}
        self.assertTrue({"find_constant", "describe", "get_specs", "ask"} <= names)
        self.assertEqual("assert_fact" in names, cyc_mcp.ALLOW_EDITS)
        r = cyc_mcp.handle({"jsonrpc": "2.0", "id": 3, "method": "nope"})
        self.assertEqual(r["error"]["code"], -32601)


class ServerCase(unittest.TestCase):
    """Drives the real server process over stdio, like an MCP client would."""
    ENV = {}

    @classmethod
    def setUpClass(cls):
        cls.proc = subprocess.Popen([sys.executable, os.path.join(ROOT, "cyc_mcp.py")],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True,
                                    env=dict(os.environ, **dict({"CYC_ALLOW_EDITS": ""}, **cls.ENV)))
        cls.next_id = 0
        init = cls.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                      "clientInfo": {"name": "test", "version": "0"}})
        assert init["result"]["serverInfo"]["name"] == "cyc-mcp"
        cls.send({"jsonrpc": "2.0", "method": "notifications/initialized"})

    @classmethod
    def tearDownClass(cls):
        cls.proc.stdin.close()
        cls.proc.wait(timeout=10)

    @classmethod
    def send(cls, msg):
        cls.proc.stdin.write(json.dumps(msg) + "\n")
        cls.proc.stdin.flush()

    @classmethod
    def rpc(cls, method, params):
        cls.next_id += 1
        cls.send({"jsonrpc": "2.0", "id": cls.next_id, "method": method, "params": params})
        return json.loads(cls.proc.stdout.readline())

    def call(self, tool, **args):
        r = self.rpc("tools/call", {"name": tool, "arguments": args})["result"]
        return r["content"][0]["text"], r["isError"]


SKIP = unittest.skipUnless(cyc_up(), "Cyc is not running on %s:%d"
                           % (cyc_mcp.CYC_HOST, cyc_mcp.CYC_PORT))


@SKIP
class IntegrationTests(ServerCase):
    def test_read_only_by_default(self):
        tools = {t["name"] for t in self.rpc("tools/list", {})["result"]["tools"]}
        self.assertEqual(tools, {"find_constant", "describe", "get_specs", "ask"})

    def test_find_constant(self):
        text, err = self.call("find_constant", text="Retriever", mode="contains")
        self.assertFalse(err)
        self.assertIn("GoldenRetriever", text)

    def test_describe(self):
        text, err = self.call("describe", concept="Dog")
        self.assertFalse(err)
        self.assertIn("Canis familiaris", text)
        self.assertIn("CanisGenus", text)

    def test_get_specs(self):
        text, err = self.call("get_specs", concept="Dog", limit=5)
        self.assertFalse(err)
        self.assertIn("showing 5", text)

    def test_ask_true_and_not_proven(self):
        text, err = self.call("ask", predicate="genls", args=["Dog", "Animal"])
        self.assertFalse(err)
        self.assertIn("TRUE", text)
        text, _ = self.call("ask", predicate="genls", args=["Dog", "Plant"])
        self.assertIn("NOT PROVEN", text)

    def test_ask_bindings(self):
        text, err = self.call("ask", predicate="isa", args=["?X", "Dog"], limit=3)
        self.assertFalse(err)
        self.assertIn("?X", text)

    def test_ask_in_microtheory(self):
        text, err = self.call("ask", predicate="genls", args=["Dog", "?X"], mt="BaseKB", limit=100)
        self.assertFalse(err)
        self.assertIn("in #$BaseKB", text)
        self.assertIn("CanisGenus", text)
        text, err = self.call("ask", predicate="genls", args=["Dog", "?X"], mt="Dog")
        self.assertTrue(err)
        self.assertIn("not a microtheory", text)
        text, err = self.call("ask", predicate="genls", args=["Dog", "?X"], mt="BaseKB) (eval 1")
        self.assertTrue(err)

    def test_ask_formula_and_justify(self):
        text, err = self.call("ask", formula="(#$genls #$Dog #$Mammal)", mt="BaseKB",
                              justify=True)
        self.assertFalse(err, text)
        self.assertIn("TRUE", text)
        self.assertIn("(#$genls #$Eutheria #$Mammal)", text)  # the expanded chain
        text, err = self.call("ask", formula="(#$and (#$isa ?X #$Dog) (#$isa ?X #$FictionalThing))",
                              limit=2)
        self.assertFalse(err, text)
        self.assertIn("?X = #$", text)
        text, err = self.call("ask", predicate="isa", args=[["HourOfDayFn", 14], "?X"], limit=2)
        self.assertFalse(err, text)
        self.assertIn("(#$HourOfDayFn 14)", text)
        _, err = self.call("ask", formula="(halt-cyc-image)")
        self.assertTrue(err)
        text, err = self.call("ask", formula="(#$genls #$Dog #$NoSuchThingXyzzy)")
        self.assertTrue(err)
        self.assertIn("find_constant", text)

    def test_injection_is_rejected_and_cyc_survives(self):
        text, err = self.call("describe", concept="Dog) (halt-cyc-image")
        self.assertTrue(err)
        self.assertIn("not a valid Cyc constant name", text)
        text, err = self.call("describe", concept="Dog")
        self.assertFalse(err)

    def test_cyc_shell_script(self):
        out = subprocess.run([os.path.join(ROOT, "scripts", "cyc"), "(genls #$Dog)"],
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0)
        self.assertEqual(out.stdout.strip(), "(#$CanisGenus)")

    def test_unknown_constant(self):
        text, err = self.call("describe", concept="NoSuchThingXyz")
        self.assertTrue(err)
        self.assertIn("find_constant", text)


TEST_CONSTANT = "ZzOpencycMcpTestConcept"


@SKIP
class EditTests(ServerCase):
    """The editing tools, on a server started with CYC_ALLOW_EDITS=1. Creates
    one test constant and kills it again."""
    ENV = {"CYC_ALLOW_EDITS": "1"}

    @classmethod
    def setUpClass(cls):
        cls.cleanup()
        super().setUpClass()

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        cls.cleanup()

    @staticmethod
    def cleanup():
        if cyc_mcp.subl('(find-constant "%s")' % TEST_CONSTANT) != "NIL":
            cyc_mcp.subl("(ke-kill-now #$%s)" % TEST_CONSTANT)

    def test_edit_cycle(self):
        c = TEST_CONSTANT
        tools = {t["name"] for t in self.rpc("tools/list", {})["result"]["tools"]}
        self.assertIn("kill_constant", tools)

        text, err = self.call("create_constant", name=c)
        self.assertFalse(err, text)
        _, err = self.call("create_constant", name=c)
        self.assertTrue(err)  # already exists

        for pred, args in [("isa", [c, "Collection"]), ("genls", [c, "Dog"]),
                           ("comment", [c, {"string": 'A "test" \\ concept'}])]:
            text, err = self.call("assert_fact", predicate=pred, args=args, mt="BaseKB")
            self.assertFalse(err, text)
        text, _ = self.call("ask", predicate="genls", args=[c, "Animal"])
        self.assertIn("TRUE", text)
        text, _ = self.call("describe", concept=c)
        self.assertIn('A "test" \\ concept', text)

        # Cyc rejects ill-formed facts and says why
        text, err = self.call("assert_fact", predicate="genls", args=[c, 42], mt="BaseKB")
        self.assertTrue(err)
        self.assertIn("not well formed", text)
        _, err = self.call("assert_fact", predicate="genls", args=[c, "Dog"])
        self.assertTrue(err)  # mt is required

        text, err = self.call("unassert_fact", predicate="genls", args=[c, "Dog"], mt="BaseKB")
        self.assertFalse(err, text)
        text, _ = self.call("ask", predicate="genls", args=[c, "Animal"])
        self.assertIn("NOT PROVEN", text)
        text, err = self.call("unassert_fact", predicate="genls", args=[c, "Dog"], mt="BaseKB")
        self.assertTrue(err)
        self.assertIn("not asserted", text)

        # a rule given as formula text, and a nested term given as JSON lists
        rule = "(#$implies (#$isa ?X #$%s) (#$isa ?X #$Animal))" % c
        text, err = self.call("assert_fact", formula=rule, mt="BaseKB")
        self.assertFalse(err, text)
        text, err = self.call("unassert_fact", formula=rule, mt="BaseKB")
        self.assertFalse(err, text)
        text, err = self.call("assert_fact", predicate="genls",
                              args=[c, ["CollectionUnionFn", ["TheSet", "Dog", "Cat"]]],
                              mt="BaseKB")
        self.assertFalse(err, text)

        text, err = self.call("kill_constant", name=c)
        self.assertFalse(err, text)
        self.assertEqual(cyc_mcp.subl('(find-constant "%s")' % c), "NIL")


if __name__ == "__main__":
    unittest.main()
