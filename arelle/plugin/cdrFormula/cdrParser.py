"""
Parser for FFIEC CDR formula expressions: the select attribute of CDR formula linkbase
resources (edits, derived concepts, UBPR ratios) and the CDR edit message labels.

Grammar, as found in published FFIEC taxonomies (Call Report 2001-2026, UBPR):

    expr       := orExpr
    orExpr     := andExpr ( ('Or' | 'Xor') andExpr )*
    andExpr    := notExpr ( 'And' notExpr )*
    notExpr    := 'Not' notExpr | compExpr
    compExpr   := concatExpr ( ('=' | '<>' | '!=' | '<' | '<=' | '>' | '>=') concatExpr )?
    concatExpr := addExpr ( '&' addExpr )*
    addExpr    := mulExpr ( ('+' | '-') mulExpr )*
    mulExpr    := unaryExpr ( ('*' | '/') unaryExpr )*
    unaryExpr  := ('-' | '+') unaryExpr | powExpr
    powExpr    := primary ( '^' unaryExpr )?
    primary    := number | string | 'TRUE' | 'FALSE' | 'NULL'
                | qname '[' periodOffset ']'        fact reference, e.g. cc:RCON2170[-P1Y/-06-end]
                | '#' qname                         concept reference (UBPR averaging and change functions)
                | name '(' ( expr ( ',' expr )* )? ')'   function call, name case insensitive
                | dottedName                        e.g. Context.Period.EndDate
                | qname                             fact reference without period offset
                | '(' expr ')'

Keywords and function names are case insensitive.  Comparison operators may contain a space (< =) or
be reversed (=>), as published edits write them. Strings may use single or double quotes,
with a doubled quote as escape.

See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

import re
from decimal import Decimal
from collections.abc import Iterator
from typing import Any


class CdrSyntaxError(Exception):
    def __init__(self, message: str, source: str, pos: int):
        self.message = message
        self.source = source
        self.pos = pos
        super().__init__(f"{message} at position {pos}: {self.excerpt()}")

    def excerpt(self, width: int = 40) -> str:
        start = max(0, self.pos - width)
        return self.source[start:self.pos] + " \u25b6 " + self.source[self.pos:self.pos + width]


# AST nodes: small classes with slots; pos is the offset of the node in its source string

class Node:
    """An expression node.  The evaluator (cdrEvaluator.evaluate) and the translator
    (cdrXbrlFormula._Translator.translate) dispatch on the node class, so a new node class needs a
    case in both.  Names, keyword operators and function names are held in lower case, and comparison
    operators in one spelling each (=, <>, <, <=, >, >=), whatever the source wrote."""
    __slots__ = ("pos",)


class Literal(Node):
    __slots__ = ("value",)  # Decimal, str, bool or None (NULL)

    def __init__(self, value: Any, pos: int):
        self.value, self.pos = value, pos

    def __repr__(self) -> str:
        return f"Literal({self.value!r})"


class FactRef(Node):
    __slots__ = ("prefix", "localName", "offset")  # offset is the period offset text, None if absent

    def __init__(self, prefix: str | None, localName: str, offset: str | None, pos: int):
        self.prefix, self.localName, self.offset, self.pos = prefix, localName, offset, pos

    def __repr__(self) -> str:
        p = f"{self.prefix}:" if self.prefix else ""
        o = f"[{self.offset}]" if self.offset is not None else ""
        return f"FactRef({p}{self.localName}{o})"


class ConceptRef(Node):
    __slots__ = ("prefix", "localName")

    def __init__(self, prefix: str | None, localName: str, pos: int):
        self.prefix, self.localName, self.pos = prefix, localName, pos

    def __repr__(self) -> str:
        return f"ConceptRef(#{self.prefix}:{self.localName})"


class Name(Node):
    __slots__ = ("name",)  # dotted name such as context.period.enddate, lower case

    def __init__(self, name: str, pos: int):
        self.name, self.pos = name, pos

    def __repr__(self) -> str:
        return f"Name({self.name})"


class Call(Node):
    __slots__ = ("name", "args")  # name lower case

    def __init__(self, name: str, args: list[Node], pos: int):
        self.name, self.args, self.pos = name, args, pos

    def __repr__(self) -> str:
        return f"Call({self.name}, {self.args!r})"


class Unary(Node):
    __slots__ = ("op", "expr")

    def __init__(self, op: str, expr: Node, pos: int):
        self.op, self.expr, self.pos = op, expr, pos

    def __repr__(self) -> str:
        return f"Unary({self.op}, {self.expr!r})"


class Binary(Node):
    __slots__ = ("op", "left", "right")  # op lower case for keyword operators

    def __init__(self, op: str, left: Node, right: Node, pos: int):
        self.op, self.left, self.right, self.pos = op, left, right, pos

    def __repr__(self) -> str:
        return f"Binary({self.op}, {self.left!r}, {self.right!r})"


# tokenizer

_NAME_START = r"A-Za-z_\u00C0-\u00D6\u00D8-\u00F6\u00F8-\u02FF\u0370-\u037D\u037F-\u1FFF"
_NAME_CHAR = _NAME_START + r"0-9\-\u00B7"
_TOKEN_RE = re.compile(
    r"(?P<ws>\s+)"
    r"|(?P<number>(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)"
    r"|(?P<string>'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\")"
    rf"|(?P<offset>(?<=\[)\s*-?P\d+[A-Za-z]?(?:/-?\d+-(?:\d+|end))?\s*(?=\]))"
    rf"|(?P<qname>[{_NAME_START}][{_NAME_CHAR}]*:[{_NAME_START}][{_NAME_CHAR}.]*)"
    rf"|(?P<name>[{_NAME_START}][{_NAME_CHAR}]*(?:\.[{_NAME_START}][{_NAME_CHAR}]*)*)"
    # comparison operators may be written with a space inside (< =, > =) or reversed (=>, = <), as
    # published edits from 2005 to 2026 do (e.g. R7020.7628, R8460.6907, R6550.1741)
    r"|(?P<cmp><\s*>|<\s*=|>\s*=|=\s*>|=\s*<|!=)"
    r"|(?P<op>[-+*/^&=<>(),\[\]#])"
)

_KEYWORD_OPS = {"and", "or", "xor", "not"}
_KEYWORD_LITERALS = {"true": True, "false": False, "null": None}
_COMPARISONS = {"=", "<>", "!=", "<", "<=", ">", ">="}
_NORMALIZED_COMPARISONS = {"<>": "<>", "!=": "<>", "<=": "<=", ">=": ">=", "=>": ">=", "=<": "<="}


def tokenize(source: str) -> list[tuple[str, str, int]]:
    """Tokens (kind, text, offset), ending with ("end", "", len(source)).  Kinds: number, string, offset
    (the text inside [...]), qname, name, kwop (And, Or, Xor, Not), op (punctuation and comparisons,
    comparisons normalized)."""
    tokens: list[tuple[str, str, int]] = []
    pos = 0
    n = len(source)
    while pos < n:
        m = _TOKEN_RE.match(source, pos)
        if m is None:
            raise CdrSyntaxError(f"unexpected character {source[pos]!r}", source, pos)
        kind = m.lastgroup or ""
        text = m.group(kind)
        if kind != "ws":
            if kind == "name" and text.lower() in _KEYWORD_OPS:
                kind = "kwop"
            elif kind == "cmp":
                kind, text = "op", _NORMALIZED_COMPARISONS[re.sub(r"\s+", "", text)]
            tokens.append((kind, text, pos))
        pos = m.end()
    tokens.append(("end", "", n))
    return tokens


class _Parser:
    def __init__(self, source: str):
        self.source = source
        self.tokens = tokenize(source)
        self.i = 0

    # token helpers
    def peek(self, k: int = 0) -> tuple[str, str, int]:
        return self.tokens[min(self.i + k, len(self.tokens) - 1)]

    def next(self) -> tuple[str, str, int]:
        tok = self.tokens[self.i]
        self.i += 1
        return tok

    def isOp(self, *ops: str) -> bool:
        kind, text, _ = self.peek()
        return kind == "op" and text in ops

    def isKw(self, *kws: str) -> bool:
        kind, text, _ = self.peek()
        return kind == "kwop" and text.lower() in kws

    def expect(self, op: str) -> int:
        kind, text, pos = self.next()
        if kind != "op" or text != op:
            raise CdrSyntaxError(f"expected {op!r}, found {text or 'end of expression'!r}", self.source, pos)
        return pos

    # grammar
    def parse(self) -> Node:
        node = self.orExpr()
        kind, text, pos = self.peek()
        if kind != "end":
            raise CdrSyntaxError(f"unexpected {text!r}", self.source, pos)
        return node

    def orExpr(self) -> Node:
        node = self.andExpr()
        while self.isKw("or", "xor"):
            _, text, pos = self.next()
            node = Binary(text.lower(), node, self.andExpr(), pos)
        return node

    def andExpr(self) -> Node:
        node = self.notExpr()
        while self.isKw("and"):
            _, _, pos = self.next()
            node = Binary("and", node, self.notExpr(), pos)
        return node

    def notExpr(self) -> Node:
        if self.isKw("not"):
            _, _, pos = self.next()
            return Unary("not", self.notExpr(), pos)
        return self.compExpr()

    def compExpr(self) -> Node:
        node = self.concatExpr()
        if self.isOp(*_COMPARISONS):
            _, text, pos = self.next()
            node = Binary("<>" if text == "!=" else text, node, self.concatExpr(), pos)
        return node

    def concatExpr(self) -> Node:
        node = self.addExpr()
        while self.isOp("&"):
            _, _, pos = self.next()
            node = Binary("&", node, self.addExpr(), pos)
        return node

    def addExpr(self) -> Node:
        node = self.mulExpr()
        while self.isOp("+", "-"):
            _, text, pos = self.next()
            node = Binary(text, node, self.mulExpr(), pos)
        return node

    def mulExpr(self) -> Node:
        node = self.unaryExpr()
        while self.isOp("*", "/"):
            _, text, pos = self.next()
            node = Binary(text, node, self.unaryExpr(), pos)
        return node

    def unaryExpr(self) -> Node:
        if self.isOp("-", "+"):
            _, text, pos = self.next()
            return Unary(text, self.unaryExpr(), pos)
        return self.powExpr()

    def powExpr(self) -> Node:
        node = self.primary()
        if self.isOp("^"):
            _, _, pos = self.next()
            node = Binary("^", node, self.unaryExpr(), pos)
        return node

    def primary(self) -> Node:
        kind, text, pos = self.next()
        if kind == "number":
            return Literal(Decimal(text), pos)
        if kind == "string":
            q = text[0]
            return Literal(text[1:-1].replace(q + q, q), pos)
        if kind == "op" and text == "(":
            node = self.orExpr()
            self.expect(")")
            return node
        if kind == "op" and text == "#":
            k2, t2, p2 = self.next()
            if k2 == "qname":
                prefix, _, local = t2.partition(":")
                return ConceptRef(prefix, local, pos)
            if k2 == "name":
                return ConceptRef(None, t2, pos)
            raise CdrSyntaxError("expected a concept name after '#'", self.source, p2)
        if kind == "qname":
            prefix, _, local = text.partition(":")
            return FactRef(prefix, local, self.periodOffset(), pos)
        if kind == "kwop" and text.lower() == "not" and self.isOp("("):
            # not(...) written as a function
            return Unary("not", self.primary(), pos)
        if kind == "name":
            lname = text.lower()
            if self.isOp("("):
                self.next()
                args: list[Node] = []
                if not self.isOp(")"):
                    args.append(self.orExpr())
                    while self.isOp(","):
                        self.next()
                        args.append(self.orExpr())
                self.expect(")")
                return Call(lname, args, pos)
            if lname in _KEYWORD_LITERALS:
                return Literal(_KEYWORD_LITERALS[lname], pos)
            if self.isOp("["):
                return FactRef(None, text, self.periodOffset(), pos)
            return Name(lname, pos)
        raise CdrSyntaxError(f"unexpected {text or 'end of expression'!r}", self.source, pos)

    def periodOffset(self) -> str | None:
        if not self.isOp("["):
            return None
        self.next()
        kind, text, pos = self.next()
        if kind != "offset":
            raise CdrSyntaxError("expected a period offset such as P0 or -P1Q", self.source, pos)
        self.expect("]")
        return text.strip()


def parse(source: str) -> Node:
    """Parse one CDR expression; raises CdrSyntaxError."""
    return _Parser(source).parse()


def walk(node: Node) -> Iterator[Node]:
    """Yield node and all its descendants."""
    yield node
    if isinstance(node, Call):
        for a in node.args:
            yield from walk(a)
    elif isinstance(node, Unary):
        yield from walk(node.expr)
    elif isinstance(node, Binary):
        yield from walk(node.left)
        yield from walk(node.right)
