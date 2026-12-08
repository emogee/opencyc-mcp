#!/usr/bin/env python3
"""cyc_mcp.py - an MCP server (stdio) giving AI assistants access to OpenCyc.

Read-only by default. Set CYC_ALLOW_EDITS=1 to add KB-editing tools
(create_constant, assert_fact, unassert_fact, kill_constant).

No dependencies beyond the Python 3.8+ standard library; the Cyc client and
CycL reader/writer live in cyc.py.

Security model: clients supply *values* (constant names, variables, numbers,
strings, nested lists of these, or CycL formula text), never SubL code. Every
value is validated, formula text is parsed and re-written as pure data, and
each tool builds its SubL from a fixed template, so a client cannot run
arbitrary code on the Cyc server. Queries are bounded by result count and
inference time.

Configuration (environment variables):
  CYC_HOST     default 127.0.0.1
  CYC_PORT     default 3601 (Cyc's SubL API port; never expose it publicly)
  CYC_TIMEOUT  socket timeout in seconds, default 60
  CYC_ALLOW_EDITS  set to 1 to enable the KB-editing tools (default off)
  CYC_CYCLIST  constant to run as and record as the author of edits, e.g.
               Lenat (default: Cyc's current user, #$Guest in OpenCyc)
"""

import json
import os
import re
import sys

import cyc
from cyc import (CYC_HOST, CYC_PORT, CycError, Constant, Variable,  # noqa: F401
                 as_cyclist, check_name, error_message, response_complete, subl, to_cycl)

ALLOW_EDITS = os.environ.get("CYC_ALLOW_EDITS", "") in ("1", "true", "yes")
QUERY_MT = "#$InferencePSC"  # query across all microtheories
MAX_TEXT = 20000  # characters returned per tool call

SERVER_INFO = {"name": "cyc-mcp", "version": "0.2.0"}
PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]


# ---------------------------------------------------------------- validation

def constant(value, field="concept"):
    """Validate a constant name and confirm it exists; return it as #$Name."""
    name = check_name(value, field)
    found = subl('(find-constant "%s")' % name)
    if found == "NIL":
        raise CycError("No Cyc constant named %r. Use find_constant to search." % name)
    return found  # e.g. #$Dog


def microtheory(value, required=False):
    """Validate a microtheory name; default is all contexts."""
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise CycError("mt is required for edits, e.g. 'BaseKB' or your own microtheory")
        return QUERY_MT
    mt = constant(value, "mt")
    if subl("(isa? %s #$Microtheory)" % mt) != "T":
        raise CycError("%s is not a microtheory (context), e.g. BaseKB or BiologyMt" % mt)
    return mt


def mcp_value(value, where, depth=0):
    """One JSON argument -> a CycL value: 'Dog' (constant), '?X' (variable),
    a number, {"string": "..."} (string literal), or a list for a nested term
    or formula, e.g. ["TimeOfDayFn", ["HourOfDayFn", 14]]."""
    if depth > cyc.MAX_DEPTH:
        raise CycError("%s is nested too deeply" % where)
    if isinstance(value, bool):
        raise CycError("%s: booleans are not supported" % where)
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, dict):
        if set(value) != {"string"} or not isinstance(value["string"], str):
            raise CycError('%s: objects must look like {"string": "text"}' % where)
        return value["string"]
    if isinstance(value, list):
        if not value:
            raise CycError("%s: empty list" % where)
        return [mcp_value(v, "%s[%d]" % (where, i), depth + 1) for i, v in enumerate(value)]
    if isinstance(value, str) and value.strip().startswith("?"):
        var = value.strip()
        if not cyc.VAR_RE.match(var):
            raise CycError("%s: %r is not a valid variable (e.g. ?X)" % (where, value))
        return Variable(var)
    return Constant(check_name(value, where))


def query_arg(value, i):
    """One argument as CycL text (kept for tests and callers)."""
    return to_cycl(mcp_value(value, "args[%d]" % i))


fact_arg = query_arg


def formula_from(args):
    """The formula from either 'formula' (CycL text) or 'predicate' + 'args'.
    Returns (python_value, cycl_text)."""
    if args.get("formula"):
        if args.get("predicate") or args.get("args"):
            raise CycError("give either formula, or predicate and args, not both")
        if not isinstance(args["formula"], str):
            raise CycError("formula must be CycL text, e.g. (#$genls #$Dog ?X)")
        return cyc.sentence(args["formula"])
    pred = args.get("predicate")
    raw_args = args.get("args")
    if not pred:
        raise CycError("give formula, or predicate and args")
    if not isinstance(raw_args, list) or not 1 <= len(raw_args) <= 5:
        raise CycError("args must be a list of 1 to 5 values")
    value = [mcp_value(pred, "predicate")] + [
        mcp_value(v, "args[%d]" % i) for i, v in enumerate(raw_args)]
    return cyc.sentence(value)


def friendly(e):
    """Add a hint to Cyc's unknown-constant errors."""
    text = str(e)
    if "is not an existing constant" in text:
        text += " Use find_constant to search."
    return CycError(text)


def clamp(value, low, high, default):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise CycError("expected a number, got %r" % (value,))
    return max(low, min(high, int(value)))


def clip(text):
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "\n...[truncated]"


# ---------------------------------------------------------------- tools

def tool_find_constant(args):
    name = check_name(args.get("text", ""), "text")
    mode = args.get("mode", "prefix")
    limit = clamp(args.get("limit"), 1, 200, 25)
    exact = subl('(find-constant "%s")' % name)
    if mode == "contains":
        if len(name) < 3:
            raise CycError("'contains' search needs at least 3 characters")
        found = subl('(constant-apropos "%s")' % name)
    elif mode == "prefix":
        found = subl('(constant-complete "%s")' % name)
    else:
        raise CycError("mode must be 'prefix' or 'contains'")
    names = re.findall(r"#\$([A-Za-z0-9_\-]+)", found)
    lines = ["Exact match: %s" % (exact[2:] if exact != "NIL" else "none")]
    lines.append("%d constant(s) by %s match%s:" % (
        len(names), mode, ", showing %d" % limit if len(names) > limit else ""))
    lines += names[:limit]
    return "\n".join(lines)


def tool_describe(args):
    c = constant(args.get("concept"))
    comment = subl("(comment %s %s)" % (c, QUERY_MT))
    isa = subl("(min-isa %s)" % c)
    genls = subl("(min-genls %s)" % c)
    if comment.startswith('"'):
        comment = re.sub(r'\\(.)', r'\1', comment[1:-1])
    return clip("Concept: %s\n\nComment: %s\n\nInstance of (isa): %s\n\n"
                "Specialization of (genls): %s" % (
                    c, comment if comment != "NIL" else "(none)", isa, genls))


def tool_get_specs(args):
    c = constant(args.get("concept"))
    limit = clamp(args.get("limit"), 1, 500, 50)
    specs = re.findall(r"#\$([A-Za-z0-9_\-]+)", subl("(max-specs %s)" % c))
    head = "%d direct specialization(s) of %s%s:" % (
        len(specs), c, ", showing %d" % limit if len(specs) > limit else "")
    return "\n".join([head] + specs[:limit])


def tool_ask(args):
    value, text = formula_from(args)
    limit = clamp(args.get("limit"), 1, 100, 20)
    seconds = clamp(args.get("max_seconds"), 1, 30, 10)
    depth = clamp(args.get("rule_depth"), 0, 3, 1)
    mt = microtheory(args.get("mt"))
    header = "Query: %s in %s" % (text, mt)
    try:
        answers = cyc.why(value, mt, limit, seconds, depth, expand=bool(args.get("justify")))
    except CycError as e:
        raise friendly(e)
    has_vars = bool(cyc.variables(value))
    if not answers:
        if has_vars:
            return ("%s\nNo answers found within %d s. (Cyc may lack the facts, need "
                    "more time, or need a higher rule_depth.)" % (header, seconds))
        return ("%s\nNOT PROVEN: Cyc found no proof within %d s at rule_depth %d "
                "(this is not the same as false)." % (header, seconds, depth))
    if args.get("justify"):
        verdict = "TRUE: Cyc proved it." if not has_vars else (
            "Answers with justifications (up to %d):" % limit)
        return clip("%s\n%s\n%s" % (header, verdict, cyc.justification_text(answers)))
    if not has_vars:
        return "%s\nTRUE: Cyc proved it." % header
    lines = [", ".join("%s = %s" % (k, cyc.cycl(v)) for k, v in a.bindings.items())
             for a in answers]
    return clip("%s\nAnswers (up to %d):\n%s" % (header, limit, "\n".join(lines)))


# ---------------------------------------------------------------- KB editing
# Only registered when CYC_ALLOW_EDITS=1. See cyc.py for the details: edits use
# ke-*-now (synchronous, transcripted, allowed for #$Guest) unless queued.

def tool_create_constant(args):
    made = cyc.create_constant(args.get("name"))
    return ("Created %s. It has no meaning yet: next assert_fact, e.g. "
            "isa %s Collection (or Individual), and genls/comment, in some mt." % (made, made))


def tool_assert_fact(args):
    value, text = formula_from(args)
    mt = microtheory(args.get("mt"), required=True)
    queued = bool(args.get("queued"))
    try:
        cyc.assert_fact(value, mt, args.get("strength", "default"), args.get("direction"),
                        queued=queued)
    except CycError as e:
        raise friendly(e)
    if queued:
        return "Queued %s in %s; Cyc's agenda applies it in a moment." % (text, mt)
    return "Asserted %s in %s." % (text, mt)


def tool_unassert_fact(args):
    value, text = formula_from(args)
    mt = microtheory(args.get("mt"), required=True)
    try:
        cyc.unassert_fact(value, mt)
    except CycError as e:
        raise friendly(e)
    return "Unasserted %s in %s." % (text, mt)


def tool_kill_constant(args):
    c = constant(args.get("name"), "name")
    cyc.kill_constant(c)
    return "Killed %s and every assertion that mentioned it." % c


_ARG_ITEMS = {"description": "A constant name ('Dog'), a variable ('?X'), a number, "
                             "{\"string\": \"text\"}, or a list for a nested term, "
                             "e.g. [\"HourOfDayFn\", 14]"}
_FORMULA = {"type": "string", "description": "Instead of predicate and args: the whole "
            "CycL formula, e.g. \"(#$implies (#$isa ?X #$Dog) (#$isa ?X #$Animal))\""}
_FACT_PROPS = {
    "formula": _FORMULA,
    "predicate": {"type": "string", "description": "e.g. 'isa', 'genls', 'comment'"},
    "args": {"type": "array", "minItems": 1, "maxItems": 5, "items": _ARG_ITEMS},
    "mt": {"type": "string", "description": "Microtheory, e.g. 'BaseKB' (required)"}}

TOOLS = {
    "find_constant": (tool_find_constant, {
        "description": "Search Cyc's ontology for constants (concepts, predicates, "
                       "individuals) by name. Use this first to find the exact name "
                       "Cyc uses, e.g. 'Dog', 'Person', 'genls'. Case-insensitive.",
        "inputSchema": {"type": "object", "properties": {
            "text": {"type": "string", "description": "Name or name fragment, e.g. 'Retriever'"},
            "mode": {"type": "string", "enum": ["prefix", "contains"], "default": "prefix"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 25}},
            "required": ["text"]}}),
    "describe": (tool_describe, {
        "description": "Describe a Cyc concept: its English comment, what it is an "
                       "instance of (isa), and what it specializes (genls).",
        "inputSchema": {"type": "object", "properties": {
            "concept": {"type": "string", "description": "Exact constant name, e.g. 'Dog'"}},
            "required": ["concept"]}}),
    "get_specs": (tool_get_specs, {
        "description": "List the direct specializations (subtypes) of a Cyc collection, "
                       "e.g. kinds of Dog.",
        "inputSchema": {"type": "object", "properties": {
            "concept": {"type": "string", "description": "Exact collection name, e.g. 'Dog'"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 500, "default": 50}},
            "required": ["concept"]}}),
    "ask": (tool_ask, {
        "description": "Ask Cyc's inference engine. Give predicate + args, e.g. 'genls', "
                       "['Dog','Animal'], or a whole CycL formula, e.g. "
                       "\"(#$and (#$isa ?X #$Dog) (#$isa ?X #$FictionalThing))\". "
                       "With no variables it checks whether the statement is provable; "
                       "with variables like ?X it returns bindings. justify=true also "
                       "returns why: the supports and the KB assertions behind them. "
                       "rule_depth is how many rules Cyc may chain (default 1; 0 = facts "
                       "and taxonomy only). Optional mt picks the context (microtheory), "
                       "e.g. 'BaseKB'; the default, InferencePSC, sees all contexts.",
        "inputSchema": {"type": "object", "properties": {
            "formula": _FORMULA,
            "predicate": {"type": "string", "description": "e.g. 'isa', 'genls'"},
            "args": {"type": "array", "minItems": 1, "maxItems": 5, "items": _ARG_ITEMS},
            "justify": {"type": "boolean", "default": False},
            "rule_depth": {"type": "integer", "minimum": 0, "maximum": 3, "default": 1},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            "max_seconds": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
            "mt": {"type": "string", "description": "Microtheory to query in, e.g. 'BaseKB'. "
                   "Default: InferencePSC (all contexts)."}}}}),
}

for _name, (_fn, _spec) in TOOLS.items():
    _spec["name"] = _name
    _spec["annotations"] = {"readOnlyHint": True, "openWorldHint": False}

EDIT_TOOLS = {
    "create_constant": (tool_create_constant, False, {
        "description": "Create a new, empty Cyc constant. Then use assert_fact to say "
                       "what it is (isa, genls, comment).",
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "e.g. 'MyNewConcept' (letters, digits, - and _)"}},
            "required": ["name"]}}),
    "assert_fact": (tool_assert_fact, False, {
        "description": "Add a fact or rule to Cyc's KB in a microtheory. Give predicate + "
                       "args, e.g. 'genls', ['MyNewConcept','Dog'], or a whole formula, "
                       "e.g. a rule \"(#$implies (#$isa ?X #$MyNewConcept) (#$isa ?X "
                       "#$Pet))\". Cyc checks it is well formed (argument types, "
                       "disjointness) and explains if it refuses. For a string use "
                       "{\"string\": \"...\"}, e.g. for 'comment'. queued=true uses "
                       "ke-assert (applied by Cyc's agenda a moment later; needs "
                       "CYC_CYCLIST, since Guest may not queue edits).",
        "inputSchema": {"type": "object", "properties": dict(_FACT_PROPS, **{
            "strength": {"type": "string", "enum": ["default", "monotonic"], "default": "default"},
            "direction": {"type": "string", "enum": ["forward", "backward"],
                          "description": "Default: Cyc's choice (facts forward, rules backward)"},
            "queued": {"type": "boolean", "default": False}}),
            "required": ["mt"]}}),
    "unassert_fact": (tool_unassert_fact, True, {
        "description": "Remove a fact or rule that was asserted in a microtheory (same "
                       "arguments as assert_fact). Fails if it is only inferred, or "
                       "asserted in another mt.",
        "inputSchema": {"type": "object", "properties": _FACT_PROPS, "required": ["mt"]}}),
    "kill_constant": (tool_kill_constant, True, {
        "description": "Delete a Cyc constant and every assertion that mentions it. "
                       "Meant for constants you created; use with care.",
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string"}}, "required": ["name"]}}),
}

if ALLOW_EDITS:
    for _name, (_fn, _destructive, _spec) in EDIT_TOOLS.items():
        _spec["name"] = _name
        _spec["annotations"] = {"readOnlyHint": False, "destructiveHint": _destructive,
                                "openWorldHint": False}
        TOOLS[_name] = (_fn, _spec)

INSTRUCTIONS = ("Access to OpenCyc 4.0, a large common-sense ontology. "
                "Use find_constant to discover exact names, then describe, get_specs, or ask "
                "(justify=true explains answers)."
                + (" Editing is enabled: create_constant, assert_fact, unassert_fact, "
                   "kill_constant. Check names with find_constant before creating, and "
                   "verify edits with ask." if ALLOW_EDITS else ""))


# ---------------------------------------------------------------- MCP / JSON-RPC

def ok(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def error(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle(msg):
    if not isinstance(msg, dict):
        return error(None, -32600, "Invalid request")
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:  # notification (e.g. notifications/initialized): no reply
        return None
    params = msg.get("params") or {}
    if method == "initialize":
        wanted = params.get("protocolVersion")
        return ok(mid, {
            "protocolVersion": wanted if wanted in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
            "instructions": INSTRUCTIONS})
    if method == "ping":
        return ok(mid, {})
    if method == "tools/list":
        return ok(mid, {"tools": [spec for _, spec in TOOLS.values()]})
    if method == "tools/call":
        name = params.get("name")
        if name not in TOOLS:
            return error(mid, -32602, "Unknown tool: %r" % (name,))
        try:
            text, is_error = TOOLS[name][0](params.get("arguments") or {}), False
        except CycError as e:
            text, is_error = str(e), True
        except Exception as e:  # never crash the server on one bad call
            text, is_error = "Internal error: %s: %s" % (type(e).__name__, e), True
        return ok(mid, {"content": [{"type": "text", "text": text}], "isError": is_error})
    return error(mid, -32601, "Method not found: %r" % (method,))


def main():
    print("cyc-mcp: serving on stdio, Cyc at %s:%d" % (CYC_HOST, CYC_PORT), file=sys.stderr)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply = error(None, -32700, "Parse error")
        else:
            reply = handle(msg)
        if reply is not None:
            sys.stdout.write(json.dumps(reply) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
