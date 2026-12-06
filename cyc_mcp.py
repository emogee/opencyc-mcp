#!/usr/bin/env python3
"""cyc_mcp.py - an MCP server (stdio) giving AI assistants read-only access to OpenCyc.

No dependencies beyond the Python 3.8+ standard library.

Security model: clients supply *values* (constant names, variables, numbers),
never SubL code. Every value is validated, and each tool builds its SubL from a
fixed template, so a client cannot run arbitrary code on the Cyc server.
Queries are bounded by result count and inference time.

Configuration (environment variables):
  CYC_HOST     default 127.0.0.1
  CYC_PORT     default 3601 (Cyc's SubL API port; never expose it publicly)
  CYC_TIMEOUT  socket timeout in seconds, default 60
"""

import json
import os
import re
import socket
import sys

CYC_HOST = os.environ.get("CYC_HOST", "127.0.0.1")
CYC_PORT = int(os.environ.get("CYC_PORT", "3601"))
CYC_TIMEOUT = float(os.environ.get("CYC_TIMEOUT", "60"))
QUERY_MT = "#$InferencePSC"  # query across all microtheories
MAX_TEXT = 20000  # characters returned per tool call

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
        first = body.strip().lstrip('"').splitlines()[0] if body.strip() else text
        raise CycError("Cyc error: " + first.rstrip('"'))
    return body.strip()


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
        comment = comment[1:-1].replace('\\"', '"')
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

INSTRUCTIONS = ("Read-only access to OpenCyc 4.0, a large common-sense ontology. "
                "Use find_constant to discover exact names, then describe, get_specs, or ask.")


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
