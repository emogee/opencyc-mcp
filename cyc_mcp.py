#!/usr/bin/env python3
"""cyc_mcp.py - an MCP server (stdio) giving AI assistants access to OpenCyc.

Read-only by default. Set CYC_ALLOW_EDITS=1 to add KB-editing tools
(create_constant, assert_fact, unassert_fact, kill_constant).

No dependencies beyond the Python 3.8+ standard library.

Security model: clients supply *values* (constant names, variables, numbers),
never SubL code. Every value is validated, and each tool builds its SubL from a
fixed template, so a client cannot run arbitrary code on the Cyc server.
Queries are bounded by result count and inference time.

Configuration (environment variables):
  CYC_HOST     default 127.0.0.1
  CYC_PORT     default 3601 (Cyc's SubL API port; never expose it publicly)
  CYC_TIMEOUT  socket timeout in seconds, default 60
  CYC_ALLOW_EDITS  set to 1 to enable the KB-editing tools (default off)
  CYC_CYCLIST  constant to record as the author of edits, e.g. CycAdministrator
               (default: Cyc's current user, #$Guest in OpenCyc)
"""

import json
import os
import re
import socket
import sys

CYC_HOST = os.environ.get("CYC_HOST", "127.0.0.1")
CYC_PORT = int(os.environ.get("CYC_PORT", "3601"))
CYC_TIMEOUT = float(os.environ.get("CYC_TIMEOUT", "60"))
ALLOW_EDITS = os.environ.get("CYC_ALLOW_EDITS", "") in ("1", "true", "yes")
CYCLIST = os.environ.get("CYC_CYCLIST", "").strip()
QUERY_MT = "#$InferencePSC"  # query across all microtheories
MAX_TEXT = 20000  # characters returned per tool call
MAX_STRING = 10000  # longest string literal accepted in assert_fact

SERVER_INFO = {"name": "cyc-mcp", "version": "0.1.0"}
PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,127}$")
VAR_RE = re.compile(r"^\?[A-Za-z][A-Za-z0-9_\-]{0,63}$")


class CycError(Exception):
    """A problem to report back to the MCP client as a tool error."""


# ---------------------------------------------------------------- Cyc client

def response_complete(text):
    """True when a Cyc API reply is complete: newline-terminated, with no open
    string and balanced parentheses. Error replies span several lines."""
    if not text.endswith("\n"):
        return False
    depth, in_str, esc = 0, False, False
    for ch in text:
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
    return not in_str and depth <= 0


def subl(expr):
    """Send one SubL expression to Cyc's API port and return the result text."""
    try:
        with socket.create_connection((CYC_HOST, CYC_PORT), timeout=CYC_TIMEOUT) as s:
            s.sendall((expr + "\r\n").encode("utf-8"))
            raw = b""
            while not response_complete(raw.decode("utf-8", "replace")):
                chunk = s.recv(65536)
                if not chunk:
                    break
                raw += chunk
    except OSError as e:
        raise CycError(
            "Cannot reach Cyc at %s:%d (%s). Is it running? Try scripts/start-cyc.sh"
            % (CYC_HOST, CYC_PORT, e))
    text = raw.decode("utf-8", "replace").strip()
    code, _, body = text.partition(" ")
    if code != "200":
        raise CycError("Cyc error: " + error_message(body) if body.strip() else text)
    return body.strip()


def error_message(body, max_lines=12):
    """Readable text from a Cyc error reply: drop the Java stack trace and the
    repeated lines Cyc's well-formedness checker emits."""
    body = body.strip()
    if body.startswith('"') and body.endswith('"'):
        body = body[1:-1]
    body = body.replace('\\"', '"')
    lines, seen = [], set()
    for line in body.splitlines():
        line = line.split(" java.lang.")[0].rstrip()
        if line.lstrip().startswith(("at ", "java.")):
            break
        if line and line not in seen:
            seen.add(line)
            lines.append(line)
    if len(lines) > max_lines:
        lines = lines[:max_lines] + ["..."]
    return "\n".join(lines)


# ---------------------------------------------------------------- validation

def check_name(value, field):
    if not isinstance(value, str):
        raise CycError("%s must be a string" % field)
    name = value.strip()
    if name.startswith("#$"):
        name = name[2:]
    if not NAME_RE.match(name):
        raise CycError("%s %r is not a valid Cyc constant name "
                       "(letters, digits, '-' and '_' only)" % (field, value))
    return name


def constant(value, field="concept"):
    """Validate a constant name and confirm it exists; return it as #$Name."""
    name = check_name(value, field)
    found = subl('(find-constant "%s")' % name)
    if found == "NIL":
        raise CycError("No Cyc constant named %r. Use find_constant to search." % name)
    return found  # e.g. #$Dog


def microtheory(value):
    """Validate an optional microtheory name; default is all contexts."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return QUERY_MT
    mt = constant(value, "mt")
    if subl("(isa? %s #$Microtheory)" % mt) != "T":
        raise CycError("%s is not a microtheory (context), e.g. BaseKB or BiologyMt" % mt)
    return mt


def query_arg(value, i):
    """Convert one ask() argument: ?VAR, a constant name, or a number."""
    if isinstance(value, bool):
        raise CycError("args[%d]: booleans are not supported" % i)
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str) and value.strip().startswith("?"):
        var = value.strip()
        if not VAR_RE.match(var):
            raise CycError("args[%d]: %r is not a valid variable (e.g. ?X)" % (i, value))
        return var.upper()
    return constant(value, "args[%d]" % i)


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
    pred = constant(args.get("predicate"), "predicate")
    raw_args = args.get("args")
    if not isinstance(raw_args, list) or not 1 <= len(raw_args) <= 5:
        raise CycError("args must be a list of 1 to 5 values")
    cyc_args = [query_arg(v, i) for i, v in enumerate(raw_args)]
    limit = clamp(args.get("limit"), 1, 100, 20)
    seconds = clamp(args.get("max_seconds"), 1, 30, 10)
    mt = microtheory(args.get("mt"))
    sentence = "(%s %s)" % (pred, " ".join(cyc_args))
    result = subl("(new-cyc-query (quote %s) %s (list :max-number %d :max-time %d))"
                  % (sentence, mt, limit, seconds))
    sentence = "%s in %s" % (sentence, mt)
    has_vars = any(a.startswith("?") for a in cyc_args)
    if not has_vars:
        verdict = ("TRUE: Cyc proved it." if result != "NIL" else
                   "NOT PROVEN: Cyc found no proof within %d s (this is not the same as false)."
                   % seconds)
        return "Query: %s\n%s" % (sentence, verdict)
    if result == "NIL":
        return ("Query: %s\nNo answers found within %d s. (Cyc may lack the facts, "
                "or need more time.)" % (sentence, seconds))
    return clip("Query: %s\nAnswers (variable bindings, up to %d):\n%s" % (sentence, limit, result))


# ---------------------------------------------------------------- KB editing
# Only registered when CYC_ALLOW_EDITS=1. Uses the ke-*-now functions, which
# run synchronously, record the operation in Cyc's transcript, and (unlike the
# queued ke-assert) work for OpenCyc's default #$Guest user.

def subl_string(value, field):
    if not isinstance(value, str):
        raise CycError("%s must be a string" % field)
    if len(value) > MAX_STRING:
        raise CycError("%s is longer than %d characters" % (field, MAX_STRING))
    return '"%s"' % value.replace("\\", "\\\\").replace('"', '\\"')


def fact_arg(value, i):
    """Convert one assert_fact() argument: a constant name, a number, or
    {"string": "..."} for a string literal. No variables: facts are ground."""
    if isinstance(value, dict) and set(value) == {"string"}:
        return subl_string(value["string"], "args[%d].string" % i)
    if isinstance(value, str) and value.strip().startswith("?"):
        raise CycError("args[%d]: variables are not allowed in assert/unassert" % i)
    if isinstance(value, dict):
        raise CycError('args[%d]: objects must look like {"string": "text"}' % i)
    return query_arg(value, i)


def fact(args):
    """Validate predicate, args and (required) mt; return (sentence, mt)."""
    pred = constant(args.get("predicate"), "predicate")
    raw_args = args.get("args")
    if not isinstance(raw_args, list) or not 1 <= len(raw_args) <= 5:
        raise CycError("args must be a list of 1 to 5 values")
    cyc_args = [fact_arg(v, i) for i, v in enumerate(raw_args)]
    if not args.get("mt"):
        raise CycError("mt is required for edits, e.g. 'BaseKB' or your own microtheory")
    mt = microtheory(args.get("mt"))
    return "(%s %s)" % (pred, " ".join(cyc_args)), mt


def as_cyclist(expr):
    """Run expr as CYC_CYCLIST, so Cyc records that constant as the author."""
    if not CYCLIST:
        return expr
    return "(clet ((*the-cyclist* %s)) %s)" % (constant(CYCLIST, "CYC_CYCLIST"), expr)


def asserted(sentence, mt):
    return subl("(find-assertions-cycl (quote %s) %s)" % (sentence, mt)) != "NIL"


def tool_create_constant(args):
    name = check_name(args.get("name"), "name")
    if subl('(find-constant "%s")' % name) != "NIL":
        raise CycError("#$%s already exists" % name)
    made = subl(as_cyclist('(ke-create-now "%s")' % name))
    if made == "NIL":
        raise CycError("Cyc refused to create %r" % name)
    return ("Created %s. It has no meaning yet: next assert_fact, e.g. "
            "isa %s Collection (or Individual), and genls/comment, in some mt." % (made, made))


def tool_assert_fact(args):
    sentence, mt = fact(args)
    strength = args.get("strength", "default")
    direction = args.get("direction")
    if strength not in ("default", "monotonic"):
        raise CycError("strength must be 'default' or 'monotonic'")
    opts = " :%s" % strength
    if direction is not None:
        if direction not in ("forward", "backward"):
            raise CycError("direction must be 'forward' or 'backward'")
        opts += " :%s" % direction
    result = subl(as_cyclist("(ke-assert-now (quote %s) %s%s)" % (sentence, mt, opts)))
    if result != "T":
        raise CycError("Cyc did not assert %s in %s (returned %s)" % (sentence, mt, result))
    return "Asserted %s in %s." % (sentence, mt)


def tool_unassert_fact(args):
    sentence, mt = fact(args)
    if not asserted(sentence, mt):
        raise CycError(
            "%s is not asserted in %s, so there is nothing to remove. It may be "
            "inferred from other assertions, or asserted in a different mt." % (sentence, mt))
    subl(as_cyclist("(ke-unassert-now (quote %s) %s)" % (sentence, mt)))
    if asserted(sentence, mt):
        raise CycError("Cyc did not remove %s from %s" % (sentence, mt))
    return "Unasserted %s in %s." % (sentence, mt)


def tool_kill_constant(args):
    c = constant(args.get("name"), "name")
    subl(as_cyclist("(ke-kill-now %s)" % c))
    if subl('(find-constant "%s")' % c[2:]) != "NIL":
        raise CycError("Cyc did not kill %s" % c)
    return "Killed %s and every assertion that mentioned it." % c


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
        "description": "Ask Cyc's inference engine a question of the form "
                       "(predicate arg1 arg2 ...). Args are constant names, variables "
                       "like '?X', or numbers. With no variables it checks whether the "
                       "statement is provable, e.g. predicate 'genls', args ['Dog','Animal']. "
                       "With variables it returns bindings, e.g. 'isa', ['?X','Dog']. "
                       "Optional mt picks the context (microtheory), e.g. 'BaseKB'; "
                       "the default, InferencePSC, sees all contexts.",
        "inputSchema": {"type": "object", "properties": {
            "predicate": {"type": "string", "description": "e.g. 'isa', 'genls'"},
            "args": {"type": "array", "minItems": 1, "maxItems": 5,
                     "items": {"type": ["string", "number"]}},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "default": 20},
            "max_seconds": {"type": "integer", "minimum": 1, "maximum": 30, "default": 10},
            "mt": {"type": "string", "description": "Microtheory to query in, e.g. 'BaseKB'. "
                   "Default: InferencePSC (all contexts)."}},
            "required": ["predicate", "args"]}}),
}

for _name, (_fn, _spec) in TOOLS.items():
    _spec["name"] = _name
    _spec["annotations"] = {"readOnlyHint": True, "openWorldHint": False}

_FACT_PROPS = {
    "predicate": {"type": "string", "description": "e.g. 'isa', 'genls', 'comment'"},
    "args": {"type": "array", "minItems": 1, "maxItems": 5,
             "description": "Constant names, numbers, or {\"string\": \"text\"} for strings",
             "items": {"anyOf": [{"type": "string"}, {"type": "number"},
                                 {"type": "object", "properties": {"string": {"type": "string"}},
                                  "required": ["string"]}]}},
    "mt": {"type": "string", "description": "Microtheory, e.g. 'BaseKB' (required)"}}

EDIT_TOOLS = {
    "create_constant": (tool_create_constant, False, {
        "description": "Create a new, empty Cyc constant. Then use assert_fact to say "
                       "what it is (isa, genls, comment).",
        "inputSchema": {"type": "object", "properties": {
            "name": {"type": "string", "description": "e.g. 'MyNewConcept' (letters, digits, - and _)"}},
            "required": ["name"]}}),
    "assert_fact": (tool_assert_fact, False, {
        "description": "Add a ground fact (predicate arg1 arg2 ...) to Cyc's KB in a "
                       "microtheory. Cyc checks it is well formed (argument types, "
                       "disjointness) and explains if it refuses. Example: predicate "
                       "'genls', args ['MyNewConcept','Dog'], mt 'BaseKB'. For a "
                       "string use {\"string\": \"...\"}, e.g. for 'comment'.",
        "inputSchema": {"type": "object", "properties": dict(_FACT_PROPS, **{
            "strength": {"type": "string", "enum": ["default", "monotonic"], "default": "default"},
            "direction": {"type": "string", "enum": ["forward", "backward"],
                          "description": "Default: Cyc's choice (facts are forward)"}}),
            "required": ["predicate", "args", "mt"]}}),
    "unassert_fact": (tool_unassert_fact, True, {
        "description": "Remove a fact that was asserted in a microtheory. Fails if the "
                       "fact is only inferred, or asserted in another mt.",
        "inputSchema": {"type": "object", "properties": _FACT_PROPS,
                        "required": ["predicate", "args", "mt"]}}),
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
                "Use find_constant to discover exact names, then describe, get_specs, or ask."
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
