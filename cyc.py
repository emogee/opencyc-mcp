"""cyc.py - a small Python client for a local Cyc (OpenCyc 4.0), stdlib only.

    >>> import cyc
    >>> cyc.ask("(#$genls #$Dog #$Mammal)", "BaseKB")
    True
    >>> cyc.ask("(#$genls #$Dog ?X)", "BaseKB")
    [{'?X': #$Dog}, {'?X': #$CanisGenus}, {'?X': #$CanineAnimal}, ...]
    >>> for answer in cyc.why("(#$genls #$Dog #$Mammal)", "BaseKB"):
    ...     print(answer)

Queries can be CycL text (a leading ' is allowed) or Python structures built
from Constant, Variable, str (a string literal), int/float, and lists. Text
is parsed and re-written before it is sent, so only CycL data, never SubL
code, reaches Cyc from ask/why/assert_fact.

Cyc's replies are parsed into Python:
  #$Dog -> Constant('Dog')       ?X -> Variable('?X')     "s" -> 's'
  (a b) -> [a, b]                (a . b) -> (a, b)        T -> True
  NIL -> []                      :KEY -> Keyword(':KEY')  other symbols -> Symbol
  #<AS:formula:mt> -> Assertion(formula, mt)               other #<...> -> Opaque

Environment: CYC_HOST (127.0.0.1), CYC_PORT (3601), CYC_TIMEOUT (60 s),
CYC_CYCLIST (run as this constant, e.g. Lenat; default Cyc's user, Guest).
"""

import math
import os
import re
import socket
from collections import namedtuple

CYC_HOST = os.environ.get("CYC_HOST", "127.0.0.1")
CYC_PORT = int(os.environ.get("CYC_PORT", "3601"))
CYC_TIMEOUT = float(os.environ.get("CYC_TIMEOUT", "60"))
CYCLIST = os.environ.get("CYC_CYCLIST", "").strip()

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,127}$")
VAR_RE = re.compile(r"^\?[A-Za-z][A-Za-z0-9_\-]{0,63}$")
KEYWORD_RE = re.compile(r"^:[A-Za-z][A-Za-z0-9_\-]{0,63}$")
MAX_DEPTH = 30
MAX_STRING = 10000


class CycError(Exception):
    """Cyc could not be reached, refused a request, or got invalid input."""


# ---------------------------------------------------------------- socket client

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
    """Send one raw SubL expression to Cyc's API port; return the reply text.
    This runs code: only pass it expressions you wrote or built safely."""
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


def as_cyclist(expr):
    """Wrap expr so it runs as CYC_CYCLIST (if set)."""
    if not CYCLIST:
        return expr
    return "(clet ((*the-cyclist* #$%s)) %s)" % (check_name(CYCLIST, "CYC_CYCLIST"), expr)


def check_name(value, field="name"):
    """Validate a constant name ('Dog' or '#$Dog'); return it without #$."""
    if not isinstance(value, str):
        raise CycError("%s must be a string" % field)
    name = value.strip()
    if name.startswith("#$"):
        name = name[2:]
    if not NAME_RE.match(name):
        raise CycError("%s %r is not a valid Cyc constant name "
                       "(letters, digits, '-' and '_' only)" % (field, value))
    return name


# ---------------------------------------------------------------- CycL values

class _Atom(object):
    __slots__ = ("name",)
    prefix = ""

    def __init__(self, name):
        self.name = name

    def __repr__(self):
        return self.prefix + self.name

    __str__ = __repr__

    def __eq__(self, other):
        return type(self) is type(other) and self.name == other.name

    def __ne__(self, other):
        return not self == other

    def __hash__(self):
        return hash((type(self).__name__, self.name))


class Constant(_Atom):
    """A Cyc constant. Constant('Dog') prints as #$Dog."""
    prefix = "#$"

    def __init__(self, name):
        _Atom.__init__(self, name[2:] if name.startswith("#$") else name)


class Variable(_Atom):
    """A CycL variable, e.g. Variable('?X')."""

    def __init__(self, name):
        _Atom.__init__(self, name.upper())


class Keyword(_Atom):
    """A SubL keyword, e.g. :TRUE-DEF."""

    def __init__(self, name):
        _Atom.__init__(self, name.upper())


class Symbol(_Atom):
    """Any other SubL symbol in a reply."""


class Opaque(_Atom):
    """An unreadable object in a reply, e.g. #<...>; name holds its text."""


Assertion = namedtuple("Assertion", "formula mt")
Assertion.__repr__ = lambda self: "#<AS:%s:%s>" % (cycl(self.formula), cycl(self.mt))

Support = namedtuple("Support", "module formula mt truth expanded")
Support.__doc__ = ("An HL support from inference, e.g. module :GENLS. expanded "
                   "lists the KB assertions behind it (from hl-justify-expanded).")

Answer = namedtuple("Answer", "bindings supports")
Answer.__doc__ = "One answer from why(): a bindings dict and its supports."


# ---------------------------------------------------------------- reader

_TOKEN_END = set(" \t\r\n()\"';")
_NUMBER_RE = re.compile(r"^[+-]?(\d+\.?\d*([eEdD][+-]?\d+)?|\.\d+([eEdD][+-]?\d+)?)$")


def parse(text):
    """Parse one CycL/SubL form from text into Python values (see module doc)."""
    p = _Reader(text)
    value = p.read()
    p.skip()
    if p.i != len(text):
        raise CycError("Unexpected text after the form: %r" % text[p.i:p.i + 40])
    return value


class _Reader(object):
    def __init__(self, text):
        self.s, self.i = text, 0

    def skip(self):
        s = self.s
        while self.i < len(s) and s[self.i] in " \t\r\n":
            self.i += 1

    def fail(self, why):
        raise CycError("Cannot read CycL at position %d: %s" % (self.i, why))

    def read(self, depth=0):
        if depth > MAX_DEPTH:
            self.fail("nested too deeply")
        self.skip()
        s = self.s
        if self.i >= len(s):
            self.fail("unexpected end of text")
        c = s[self.i]
        if c == "(":
            return self.read_list(depth)
        if c == ")":
            self.fail("unexpected ')'")
        if c == '"':
            return self.read_string()
        if c == "'":
            self.i += 1
            return [Symbol("QUOTE"), self.read(depth + 1)]
        if s.startswith("#<AS:", self.i):
            return self.read_assertion(depth)
        if s.startswith("#<", self.i):
            return self.read_opaque()
        tok = self.read_token()
        if tok.startswith("#$"):
            if len(tok) == 2:
                self.fail("empty constant name")
            return Constant(tok)  # lenient here; to_cycl validates before sending
        if tok.startswith("?"):
            return Variable(tok)
        if tok.startswith(":"):
            return Keyword(tok)
        if _NUMBER_RE.match(tok):
            t = tok.replace("d", "e").replace("D", "e")
            return int(t) if re.match(r"^[+-]?\d+$", t) else float(t)
        up = tok.upper()
        if up == "T":
            return True
        if up == "NIL":
            return []
        return Symbol(up)

    def read_token(self):
        start = self.i
        while self.i < len(self.s) and self.s[self.i] not in _TOKEN_END:
            self.i += 1
        if self.i == start:
            self.fail("unexpected %r" % self.s[self.i])
        return self.s[start:self.i]

    def read_list(self, depth):
        self.i += 1
        items = []
        while True:
            self.skip()
            if self.i >= len(self.s):
                self.fail("missing ')'")
            if self.s[self.i] == ")":
                self.i += 1
                return items
            if (self.s[self.i] == "." and self.i + 1 < len(self.s)
                    and self.s[self.i + 1] in " \t\r\n"):
                self.i += 1
                tail = self.read(depth + 1)
                self.skip()
                if not self.s.startswith(")", self.i) or len(items) != 1:
                    self.fail("only (a . b) pairs are supported")
                self.i += 1
                return (items[0], tail)
            items.append(self.read(depth + 1))

    def read_string(self):
        self.i += 1
        out = []
        while self.i < len(self.s):
            c = self.s[self.i]
            if c == "\\" and self.i + 1 < len(self.s):
                out.append(self.s[self.i + 1])
                self.i += 2
                continue
            if c == '"':
                self.i += 1
                return "".join(out)
            out.append(c)
            self.i += 1
        self.fail("unterminated string")

    def read_assertion(self, depth):
        self.i += len("#<AS:")
        formula = self.read(depth + 1)
        if not self.s.startswith(":", self.i):
            return self.read_opaque_rest("#<AS:")
        self.i += 1
        m = re.compile(r"#\$[^\s()\"'>]+").match(self.s, self.i)
        if m:  # the mt is a constant directly followed by '>'
            mt, self.i = Constant(m.group(0)), m.end()
        else:
            mt = self.read(depth + 1)
        if not self.s.startswith(">", self.i):
            self.fail("bad assertion object")
        self.i += 1
        return Assertion(formula, mt)

    def read_opaque(self):
        self.i += 2
        return self.read_opaque_rest("#<")

    def read_opaque_rest(self, head):
        start, level = self.i, 1
        while self.i < len(self.s):
            c = self.s[self.i]
            self.i += 1
            if c == "<":
                level += 1
            elif c == ">":
                level -= 1
                if level == 0:
                    return Opaque(head + self.s[start:self.i])
        self.fail("unterminated #<...>")


# ---------------------------------------------------------------- writer

def to_cycl(value, _depth=0):
    """Write a Python value as CycL *data*, strictly. Accepts Constant,
    Variable, Keyword, str (string literal), int, float, and non-empty lists.
    Anything else (symbols, booleans, opaque objects) is refused, so the
    result can be quoted and sent to Cyc without running code."""
    if _depth > MAX_DEPTH:
        raise CycError("formula is nested too deeply")
    if isinstance(value, Constant):
        return "#$" + check_name(value.name, "constant")
    if isinstance(value, Variable):
        if not VAR_RE.match(value.name):
            raise CycError("%r is not a valid variable (e.g. ?X)" % value.name)
        return value.name
    if isinstance(value, Keyword):
        if not KEYWORD_RE.match(value.name):
            raise CycError("%r is not a valid keyword" % value.name)
        return value.name
    if isinstance(value, bool):
        raise CycError("booleans are not CycL terms")
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise CycError("numbers must be finite")
        return repr(value)
    if isinstance(value, str):
        if len(value) > MAX_STRING:
            raise CycError("string is longer than %d characters" % MAX_STRING)
        return '"%s"' % value.replace("\\", "\\\\").replace('"', '\\"')
    if isinstance(value, list):
        if not value:
            raise CycError("empty lists are not CycL formulas")
        return "(%s)" % " ".join(to_cycl(v, _depth + 1) for v in value)
    raise CycError("cannot send %s %r to Cyc as data" % (type(value).__name__, value))


def cycl(value):
    """Display any parsed value as CycL text (lenient; for printing only)."""
    if isinstance(value, (_Atom, Assertion)):
        return repr(value)
    if value is True:
        return "T"
    if isinstance(value, str):
        return '"%s"' % value.replace("\\", "\\\\").replace('"', '\\"')
    if isinstance(value, tuple) and len(value) == 2 and not isinstance(value, Support):
        return "(%s . %s)" % (cycl(value[0]), cycl(value[1]))
    if isinstance(value, list):
        return "(%s)" % " ".join(cycl(v) for v in value) if value else "NIL"
    return str(value)


def sentence(value):
    """A formula from CycL text or a Python structure, validated as data.
    Returns (python_value, cycl_text)."""
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("'"):
            text = text[1:]
        if text.lower().startswith("(quote ") and text.endswith(")"):
            text = text[len("(quote "):-1]
        value = parse(text)
    if not isinstance(value, list) or not value:
        raise CycError("a formula must be a list like (#$genls #$Dog #$Mammal)")
    return value, to_cycl(value)


def term(value, field="mt"):
    """A constant or NAT from 'BaseKB', '#$BaseKB', a Constant, CycL text in
    parentheses, or a list. Returns CycL text."""
    if isinstance(value, str):
        text = value.strip()
        value = parse(text) if text.startswith("(") else Constant(check_name(text, field))
    return to_cycl(value)


def variables(value):
    """The variables in a parsed formula, in order of first appearance."""
    found = []

    def walk(v):
        if isinstance(v, Variable):
            if v not in found:
                found.append(v)
        elif isinstance(v, list):
            for x in v:
                walk(x)
    walk(value)
    return found


# ---------------------------------------------------------------- queries

def _bindings(binding_list):
    """Cyc's ((?X . #$Dog) (?Y #$FooFn 1)) -> {'?X': #$Dog, '?Y': [#$FooFn, 1]}."""
    out = {}
    for b in binding_list:
        if isinstance(b, tuple):
            out[str(b[0])] = b[1]
        elif isinstance(b, list) and b and isinstance(b[0], Variable):
            out[str(b[0])] = b[1:]  # (?Y . (#$FooFn 1)) prints as (?Y #$FooFn 1)
    return out


def _query(formula, mt, limit, max_seconds, rule_depth, extra=""):
    _, text = sentence(formula)
    limit = min(limit or PRINT_LIMIT, PRINT_LIMIT)
    props = ["%s %d" % (k, v) for k, v in (
        (":max-number", limit), (":max-time", max_seconds),
        (":max-transformation-depth", rule_depth)) if v is not None]
    expr = "(new-cyc-query (quote %s) %s (list %s%s))" % (
        text, term(mt), " ".join(props), extra)
    return [r for r in parse(subl(expr)) if isinstance(r, list)]  # drops a "..."


PRINT_LIMIT = 100  # Cyc prints at most 100 list items, then "..."


def ask(formula, mt="InferencePSC", limit=PRINT_LIMIT, max_seconds=30, rule_depth=1):
    """Ask Cyc. Closed formula -> True / False (False means not proven).
    With variables -> list of {'?X': value} dicts (empty if none found).
    rule_depth is :max-transformation-depth: 0 uses only facts and the
    taxonomy, 1 also chains through one rule, and so on. Cyc prints at most
    100 answers, so limit is capped there."""
    value, _ = sentence(formula)
    result = _query(value, mt, limit, max_seconds, rule_depth)
    if not variables(value):
        return bool(result)
    return [_bindings(b) for b in result]


def why(formula, mt="InferencePSC", limit=PRINT_LIMIT, max_seconds=30, rule_depth=1,
        expand=True):
    """Ask Cyc and justify each answer. Returns a list of Answer(bindings,
    supports); empty if not proven. supports holds KB Assertions (e.g. the
    rules used) and HL Supports; with expand=True each Support's .expanded
    lists the KB assertions behind it (e.g. the genls chain)."""
    result = _query(formula, mt, limit, max_seconds, rule_depth,
                    " :return :bindings-and-supports")
    answers = []
    for item in result:
        binding_list, raw_supports = item[0], item[1] if len(item) > 1 else []
        supports = [_support(s, expand) for s in raw_supports]
        answers.append(Answer(_bindings(binding_list), supports))
    return answers


def _support(s, expand):
    if not (isinstance(s, list) and len(s) == 4 and isinstance(s[0], Keyword)):
        return s  # an Assertion, or something unexpected: pass it through
    module, formula, mt, truth = s
    expanded = []
    if expand:
        try:
            expanded = parse(subl("(hl-justify-expanded (list %s (quote %s) %s %s))" % (
                to_cycl(module), to_cycl(formula), to_cycl(mt), to_cycl(truth))))
        except CycError:
            expanded = []
    return Support(module, formula, mt, truth, expanded)


def justification_text(answers):
    """Format why() results as indented text."""
    lines = []
    for n, a in enumerate(answers, 1):
        head = ", ".join("%s = %s" % (k, cycl(v)) for k, v in a.bindings.items())
        lines.append("Answer %d%s" % (n, ": " + head if head else ""))
        for s in a.supports:
            if isinstance(s, Support):
                lines.append("  %s in %s  [%s]" % (cycl(s.formula), cycl(s.mt), s.module))
                for e in s.expanded:
                    lines.append("      %s" % _assertion_text(e))
            else:
                lines.append("  %s" % _assertion_text(s))
    return "\n".join(lines)


def _assertion_text(a):
    if isinstance(a, Assertion):
        return "%s in %s" % (cycl(a.formula), cycl(a.mt))
    return cycl(a)


# ---------------------------------------------------------------- editing

def _assert_args(formula, mt):
    value, text = sentence(formula)
    if any(isinstance(a, Variable) for a in value[1:]):
        raise CycError("variables may only appear inside a nested formula (e.g. in a "
                       "rule like (#$implies ...)), not as direct arguments")
    return text, term(mt)


def assert_fact(formula, mt, strength="default", direction=None, queued=False):
    """Assert a formula (a fact, or a rule like (#$implies ...)) in mt.
    queued=True uses ke-assert, which Cyc's agenda applies a moment later and
    which needs CYC_CYCLIST (it is refused for #$Guest); otherwise
    ke-assert-now, which applies it at once. Raises CycError with Cyc's reason
    if the formula is not well formed."""
    text, mt_text = _assert_args(formula, mt)
    if strength not in ("default", "monotonic"):
        raise CycError("strength must be 'default' or 'monotonic'")
    opts = " :%s" % strength
    if direction is not None:
        if direction not in ("forward", "backward"):
            raise CycError("direction must be 'forward' or 'backward'")
        opts += " :%s" % direction
    fn = "ke-assert" if queued else "ke-assert-now"
    result = subl(as_cyclist("(%s (quote %s) %s%s)" % (fn, text, mt_text, opts)))
    if result != "T":
        raise CycError("Cyc did not assert %s in %s (returned %s)" % (text, mt_text, result))
    return True


def is_asserted(formula, mt):
    """True if formula is asserted (not merely inferable) in mt."""
    _, text = sentence(formula)
    return subl("(find-assertions-cycl (quote %s) %s)" % (text, term(mt))) != "NIL"


def unassert_fact(formula, mt):
    """Remove an asserted formula from mt. Raises CycError if it isn't asserted
    there (ke-unassert-now itself would silently return T)."""
    text, mt_text = _assert_args(formula, mt)
    if not is_asserted(text, mt_text):
        raise CycError(
            "%s is not asserted in %s, so there is nothing to remove. It may be "
            "inferred from other assertions, or asserted in a different mt." % (text, mt_text))
    subl(as_cyclist("(ke-unassert-now (quote %s) %s)" % (text, mt_text)))
    if is_asserted(text, mt_text):
        raise CycError("Cyc did not remove %s from %s" % (text, mt_text))
    return True


def find_constant(name):
    """Constant(name) if it exists, else None."""
    found = subl('(find-constant "%s")' % check_name(name))
    return None if found == "NIL" else parse(found)


def create_constant(name):
    """Create a new, empty constant; return it."""
    name = check_name(name)
    if find_constant(name):
        raise CycError("#$%s already exists" % name)
    made = parse(subl(as_cyclist('(ke-create-now "%s")' % name)))
    if not isinstance(made, Constant):
        raise CycError("Cyc refused to create %r" % name)
    return made


def kill_constant(name):
    """Delete a constant and every assertion that mentions it."""
    c = find_constant(name)
    if not c:
        raise CycError("No Cyc constant named %r" % check_name(name))
    subl(as_cyclist("(ke-kill-now %s)" % to_cycl(c)))
    if find_constant(c.name):
        raise CycError("Cyc did not kill %s" % c)
    return True
