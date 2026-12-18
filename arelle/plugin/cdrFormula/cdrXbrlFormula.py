"""
Translates CDR edits into an XBRL Formula 1.0 linkbase of value assertions, so that Arelle's formula
processor can run them and its results can be compared with the CDR interpreter's.

Each edit becomes a value assertion with the edit's name as id.  The CDR's strict NULL semantics carry
over as follows:

- Every fact reference is a fact variable with fallback (): a missing fact is the empty sequence.
- The expression is translated so that the empty sequence propagates the way NULL does.  Arithmetic and
  value comparisons propagate it already.  And, Or, Not and If go through "for" over their operands,
  so that an empty operand gives an empty result.  ExistingOf takes the first non-empty argument.
- The translated expression is the select of a general variable with bindAsSequence="false", and the
  assertion tests that variable.  An empty result therefore binds nothing, and the assertion is not
  evaluated: it is undecided, as in the interpreter.  Otherwise it is satisfied or not satisfied.
- Each assertion also has an anchor fact variable, bound to total assets at the report date, so that
  an edit is evaluated even when every fact it refers to is missing (see ANCHOR_CONCEPTS).
- Fact variables cover concept, period and unit, and implicit filtering matches the entity.

Period offsets become parameters computed from the report date parameter cdr:reportDate.  That
parameter defaults to the latest period end in the instance.  Each fact variable selects one concept
whose period (instant or end date) is the offset date.  The prior periods must be in the same
instance, merged with it.

Assertion ids are the edit names, with characters that an XML id cannot hold replaced by "_", and "_"
prefixed to a name that cannot start one (the edits named 031 and 041 become _031 and _041).

Not translated (the edit is left out and listed in the cdrFormula:xbrlFormulaSaved message): names
other than Context.Period.EndDate, the UBPR functions and their concept references (#uc:...),
IntToString, DateDiff, IsNil, Round or Truncate with digits that are not a literal, and period offsets
other than P0, -PnQ, -PnY, -PnM, -PnZ and -PnY/-mm-end.  None of the Call Report edits of 2026 needs
any of these.

Running the linkbase.  Save it with --cdr-save-xbrl-formula FILE during validation (-v); the edits of
the loaded taxonomy are translated.  Then merge the instance with its prior quarters into one instance
that refers to the linkbase with a linkbaseRef, and validate that instance with
--formulaAsserResultCounts, so that Arelle logs each assertion's counts.  Do not load the linkbase with
--import: Arelle stops before validation when loading logged errors, and the FFIEC taxonomies always
log schema errors (v301 has unresolved namespaces).  With -v --cdr-trace on the same run, the
interpreter logs each edit's outcome too, for comparison.

Performance.  Compiling the 3,615 edits of 2026 takes about 35 secs; evaluating them all on one report
takes about 15 secs.  Two choices keep evaluation fast:
- implicitFiltering="true" with every fact variable covering concept, period and unit.  With implicit
  filtering off, Arelle also tries the fallback of each variable whose fact exists, so an edit with k
  fact references walks 2^k bindings (one edit took 13 secs).
- The anchor is a single concept.  Binding all facts of a report as a sequence costs n^2 aspect
  matches in Arelle, 1 to 5 secs per assertion.

See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from decimal import Decimal
from typing import Any
from xml.sax.saxutils import quoteattr

from arelle.ModelDtsObject import ModelConcept

from .cdrParser import Binary, Call, ConceptRef, FactRef, Literal, Name, Node, Unary

CDR_XF_NS = "http://arelle.org/cdrFormula/xbrl-formula"


# Total assets, which every Call Report reports at the report date: RCON2170 on the 041 and 051 forms,
# RCFD2170 on the 031 (every bank of 2026-09-30 reports one of them).  It anchors each assertion (see
# formulaLinkbase).
ANCHOR_CONCEPTS = ("RCON2170", "RCFD2170")


class NotTranslatable(Exception):
    pass


class ConceptKinds:
    """Concept QName and kind (number, string, boolean) by local name, case-insensitive."""

    def __init__(self, concepts: Iterable[ModelConcept]):
        self.byName: dict[str, ModelConcept] = {}
        for c in concepts:
            if c.name and c.isItem:
                self.byName.setdefault(c.name.upper(), c)

    def lookup(self, localName: str) -> tuple[str, str, str] | None:
        """(namespace, local name, kind) of a concept, or None if the DTS has no such concept."""
        c = self.byName.get(localName.upper())
        if c is None or c.qname is None or not c.name:
            return None
        typeName = c.typeQname.localName if c.typeQname is not None else ""
        if typeName == "booleanItemType" or c.baseXsdType == "boolean":
            kind = "boolean"
        elif typeName in ("stringItemType", "normalizedStringItemType", "tokenItemType") or c.baseXsdType in ("string", "normalizedString", "token"):
            kind = "string"
        else:
            kind = "number"  # monetary, integer, pure, and FFIEC types that do not resolve in v301
        return c.qname.namespaceURI or "", c.name, kind


def offsetName(offset: str | None) -> str:
    if offset in (None, "", "P0"):
        return "P0"
    return re.sub(r"[^A-Za-z0-9]", "_", offset or "")


class _Translator:
    def __init__(self, kinds: ConceptKinds):
        self.kinds = kinds
        self.variables: dict[str, tuple[str, str, str | None]] = {}  # variable name -> (namespace, local name, offset)
        self.offsets: set[str | None] = set()
        self.temps = 0

    def temp(self) -> str:
        self.temps += 1
        return f"$t{self.temps}"

    def lift(self, args: list[str], body: Callable[[list[str]], str]) -> str:
        """An expression that is empty when any argument is empty, else body over the argument values."""
        names = [self.temp() for _ in args]
        binds = ", ".join(f"{n} in {a}" for n, a in zip(names, args))
        return f"(for {binds} return {body(names)})"

    def translate(self, node: Node) -> str:
        if isinstance(node, Literal):
            v = node.value
            if v is None:
                return "()"
            if isinstance(v, bool):
                return "true()" if v else "false()"
            if isinstance(v, Decimal):
                return format(v, "f")
            return "'" + str(v).replace("'", "''") + "'"
        if isinstance(node, FactRef):
            found = self.kinds.lookup(node.localName)
            if found is None:
                return "()"  # no such concept: never reported
            ns, localName, kind = found
            varName = f"{localName}_{offsetName(node.offset)}"
            self.variables[varName] = (ns, localName, node.offset)
            self.offsets.add(None if offsetName(node.offset) == "P0" else node.offset)
            if kind == "number":
                return f"xs:decimal(${varName})"
            if kind == "boolean":
                return f"xs:boolean(${varName})"
            return f"data(${varName})"
        if isinstance(node, Name):
            if node.name == "context.period.enddate":
                return "$cdr:reportDate"
            raise NotTranslatable(f"name {node.name}")
        if isinstance(node, ConceptRef):
            raise NotTranslatable("concept reference")
        if isinstance(node, Unary):
            e = self.translate(node.expr)
            if node.op == "not":
                return self.lift([e], lambda a: f"not({a[0]})")
            return f"(-{e})" if node.op == "-" else e
        if isinstance(node, Binary):
            return self.binary(node)
        if isinstance(node, Call):
            return self.call(node)
        raise NotTranslatable(f"node {node!r}")

    COMPARISONS = {"=": "eq", "<>": "ne", "<": "lt", "<=": "le", ">": "gt", ">=": "ge"}

    ARITHMETIC = {"+": 1, "-": 1, "*": 2}

    def binary(self, node: Binary) -> str:
        # chains are emitted flat: Arelle's XPath parser recurses once per nesting level
        op = node.op
        if op in ("and", "or"):
            operands = [self.translate(n) for n in self.chain(node, op)]
            return self.lift(operands, lambda v: "(" + f" {op} ".join(v) + ")")
        if op in self.ARITHMETIC:
            return "(" + self.arithmetic(node) + ")"
        a, b = self.translate(node.left), self.translate(node.right)
        if op == "xor":
            return self.lift([a, b], lambda v: f"({v[0]} ne {v[1]})")
        if op in self.COMPARISONS:
            return f"({a} {self.COMPARISONS[op]} {b})"
        if op == "/":
            return self.lift([b], lambda v: f"(if ({v[0]} eq 0) then () else ({a} div {v[0]}))")
        if op == "&":
            return f"concat(string({a}), string({b}))"
        raise NotTranslatable(f"operator {op}")

    @staticmethod
    def chain(node: Node, op: str) -> list[Node]:
        """The operands of a chain of one associative operator, left to right."""
        out: list[Node] = []
        stack = [node]
        while stack:
            n = stack.pop()
            if isinstance(n, Binary) and n.op == op:
                stack.extend((n.right, n.left))
            else:
                out.append(n)
        return out

    def arithmetic(self, node: Binary) -> str:
        """An arithmetic expression without outer parentheses, parenthesized only where precedence needs it."""
        prec = self.ARITHMETIC[node.op]
        left, right = node.left, node.right
        if isinstance(left, Binary) and self.ARITHMETIC.get(left.op, 0) >= prec:
            ls = self.arithmetic(left)
        else:
            ls = self.translate(left)
        if isinstance(right, Binary) and self.ARITHMETIC.get(right.op, 0) > prec:
            rs = self.arithmetic(right)
        else:
            rs = self.translate(right)
        return f"{ls} {node.op} {rs}"

    def call(self, node: Call) -> str:
        name = node.name
        args = node.args
        if name == "if":
            if len(args) != 3:
                raise NotTranslatable("if arity")
            c, t, f = (self.translate(a) for a in args)
            return self.lift([c], lambda v: f"(if ({v[0]}) then {t} else {f})")
        if name == "existingof":
            return "(" + ", ".join(self.translate(a) for a in args) + ")[1]"
        if name == "existsnonempty":
            (x,) = (self.translate(a) for a in args)
            return f"exists({x}[normalize-space(string(.)) ne ''])"
        if name == "existsnonnil":
            (x,) = (self.translate(a) for a in args)
            return f"exists({x})"
        if name in ("yearof", "monthof", "dayof"):
            part = {"yearof": "year", "monthof": "month", "dayof": "day"}[name]
            (x,) = (self.translate(a) for a in args)
            return self.lift([x], lambda v: f"{part}-from-date(xs:date({v[0]}))")
        if name in ("min", "max"):
            xs = [self.translate(a) for a in args]
            return self.lift(xs, lambda v: f"{name}(({', '.join(v)}))")
        if name == "abs":
            (x,) = (self.translate(a) for a in args)
            return f"abs({x})"
        if name in ("truncate", "trunc"):
            x = self.translate(args[0])
            digits = self._digits(args)
            scale = f" * {10 ** digits}" if digits else ""
            unscale = f" div {10 ** digits}" if digits else ""
            return self.lift([x], lambda v: f"(if ({v[0]} ge 0) then floor({v[0]}{scale}) else ceiling({v[0]}{scale})){unscale}")
        if name == "round":
            x = self.translate(args[0])
            digits = self._digits(args)
            m = 10 ** digits  # half away from zero
            return self.lift([x], lambda v: f"((if ({v[0]} ge 0) then 1 else -1) * floor(abs({v[0]}) * {m} + 0.5) div {m})")
        if name == "len":
            (x,) = (self.translate(a) for a in args)
            return self.lift([x], lambda v: f"string-length(string({v[0]}))")
        if name in ("upper", "lower"):
            (x,) = (self.translate(a) for a in args)
            return self.lift([x], lambda v: f"{name}-case(string({v[0]}))")
        if name == "not":
            (x,) = (self.translate(a) for a in args)
            return self.lift([x], lambda v: f"not({v[0]})")
        if name == "in":
            x = self.translate(args[0])
            rest = [self.translate(a) for a in args[1:]]
            return self.lift([x], lambda v: f"(string({v[0]}) = ({', '.join(f'string({r})' for r in rest)}))")
        raise NotTranslatable(f"function {name}")

    @staticmethod
    def _digits(args: list[Node]) -> int:
        if len(args) < 2:
            return 0
        d = args[1]
        if isinstance(d, Literal) and isinstance(d.value, Decimal):
            return int(d.value)
        raise NotTranslatable("digits not a literal")


def _offsetDateExpr(offset: str | None) -> str:
    """XPath for the period-end dateTime of an offset, from $cdr:reportDate (a month end).  XBRL instants
    and end dates are compared as the following midnight."""
    if offset in (None, "", "P0"):
        return "xs:dateTime($cdr:reportDate) + xs:dayTimeDuration('P1D')"
    # as cdrEvaluator.offsetDate: n quarters, years or months back, then optionally a fixed month of that year
    m = re.fullmatch(r"-P(\d+)([QYMZ])(?:/-(\d\d)-end)?", offset or "")
    if m is None:
        raise NotTranslatable(f"period offset {offset}")
    n, unit, month = int(m.group(1)), m.group(2), m.group(3)
    firstOfNext = "(xs:date($cdr:reportDate) + xs:dayTimeDuration('P1D'))"
    if unit == "Z":  # December n years back
        return f"xs:dateTime(xs:date(concat(string(year-from-date(xs:date($cdr:reportDate)) - {n - 1}), '-01-01')))"
    months = n * {"Q": 3, "Y": 12, "M": 1}[unit]
    shifted = f"({firstOfNext} - xs:yearMonthDuration('P{months}M'))"  # first of the month after the target month end
    if month:
        year = f"year-from-date({shifted} - xs:dayTimeDuration('P1D'))"
        mm = int(month)
        if mm == 12:
            return f"xs:dateTime(xs:date(concat(string({year} + 1), '-01-01')))"
        return f"xs:dateTime(xs:date(concat(string({year}), '-{mm + 1:02d}-01')))"
    return f"xs:dateTime({shifted})"


def formulaLinkbase(edits: list[tuple[str, Node]], concepts: Iterable[ModelConcept]) -> tuple[str, dict[str, str]]:
    """The linkbase document for the edits (name, parsed expression), and the edits not translated
    with the reason."""
    kinds = ConceptKinds(concepts)
    anchors = [found[:2] for found in (kinds.lookup(n) for n in ANCHOR_CONCEPTS) if found is not None]
    skipped: dict[str, str] = {}
    assertions: list[str] = []
    variables: dict[str, tuple[str, str, str | None]] = {}
    offsets: set[str | None] = {None}
    arcs: list[str] = []
    seenIds: set[str] = set()
    for i, (name, prog) in enumerate(edits):
        t = _Translator(kinds)
        try:
            select = t.translate(prog)
            for o in t.offsets:
                _offsetDateExpr(o)
        except NotTranslatable as err:
            skipped[name] = str(err)
            continue
        asrtId = re.sub(r"[^A-Za-z0-9_.-]", "_", name)
        if not re.match(r"[A-Za-z_]", asrtId):
            asrtId = "_" + asrtId
        while asrtId in seenIds:
            asrtId += "_"
        seenIds.add(asrtId)
        label = f"a{i}"
        assertions.append(f'  <va:valueAssertion xlink:type="resource" xlink:label="{label}" id="{asrtId}" '
                          f'aspectModel="non-dimensional" implicitFiltering="true" test="$result"/>\n'
                          f'  <variable:generalVariable xlink:type="resource" xlink:label="{label}_r" bindAsSequence="false" '
                          f'select={quoteattr(select)}/>\n'
                          f'  <variable:variableArc xlink:type="arc" xlink:arcrole="http://xbrl.org/arcrole/2008/variable-set" '
                          f'xlink:from="{label}" xlink:to="{label}_r" name="result"/>\n')
        for varName in (["anchor"] if anchors else []) + sorted(t.variables):
            arcs.append(f'  <variable:variableArc xlink:type="arc" xlink:arcrole="http://xbrl.org/arcrole/2008/variable-set" '
                        f'xlink:from="{label}" xlink:to="v_{varName}" name="{varName}"/>\n')
        variables.update(t.variables)
        offsets |= t.offsets

    namespaces: dict[str, str] = {}
    parts: list[str] = []
    parts.append('  <variable:parameter xlink:type="resource" xlink:label="p_reportDate" name="cdr:reportDate" as="xs:date" '
                 'select="max(for $p in /xbrli:xbrl/xbrli:context/xbrli:period return xs:date(substring(normalize-space(string(($p/xbrli:instant, $p/xbrli:endDate)[1])), 1, 10)))"/>\n')
    for o in sorted(offsets, key=lambda o: o or ""):
        parts.append(f'  <variable:parameter xlink:type="resource" xlink:label="p_{offsetName(o)}" name="cdr:end_{offsetName(o)}" '
                     f'as="xs:dateTime" select={quoteattr(_offsetDateExpr(o))}/>\n')
        parts.append(f'  <pf:period xlink:type="resource" xlink:label="pf_{offsetName(o)}" '
                     f'test="(if (xfi:is-instant-period(.)) then xfi:period-instant(.) else xfi:period-end(.)) eq $cdr:end_{offsetName(o)}"/>\n')
    # every fact variable covers concept, period and unit, so implicit filtering matches only the entity.
    # (With implicit filtering off, Arelle also tries the fallback of each optional variable whose fact
    # exists, so that an edit with k fact references walks 2^k bindings.)
    parts.append('  <acf:aspectCover xlink:type="resource" xlink:label="acf_unit"><acf:aspect>unit</acf:aspect></acf:aspectCover>\n')
    # The anchor binds total assets at the report date (ANCHOR_CONCEPTS), as a sequence, so that each
    # assertion has a fact variable that does not fall back.  Without it, an edit whose referenced facts
    # are all missing would not be evaluated (XBRL Variables skips an evaluation in which every fact
    # variable has fallen back), though the interpreter decides it: e.g. R0002.7523 exists($RCONB544)
    # is false when the vendor code is absent.  The anchor is a concept that is always reported, not
    # every fact of the report: binding n facts as a sequence costs n^2 aspect matches in Arelle (1 to 5
    # secs per assertion), while this sequence has one fact, or two.
    if anchors:
        anchorQnames = ""
        for ns, localName in anchors:
            prefix = namespaces.setdefault(ns, f"c{len(namespaces)}")
            anchorQnames += f"<cf:concept><cf:qname>{prefix}:{localName}</cf:qname></cf:concept>"
        parts.append(f'  <cf:conceptName xlink:type="resource" xlink:label="cf_anchor">{anchorQnames}</cf:conceptName>\n'
                     '  <variable:factVariable xlink:type="resource" xlink:label="v_anchor" bindAsSequence="true"/>\n')
        for to in ("cf_anchor", "pf_P0", "acf_unit"):
            parts.append(f'  <variable:variableFilterArc xlink:type="arc" xlink:arcrole="http://xbrl.org/arcrole/2008/variable-filter" '
                         f'xlink:from="v_anchor" xlink:to="{to}" complement="false" cover="true"/>\n')
    conceptFilters: set[str] = set()
    for varName, (ns, localName, offset) in sorted(variables.items()):
        prefix = namespaces.setdefault(ns, f"c{len(namespaces)}")
        parts.append(f'  <variable:factVariable xlink:type="resource" xlink:label="v_{varName}" bindAsSequence="false" fallbackValue="()"/>\n')
        if localName not in conceptFilters:
            conceptFilters.add(localName)
            parts.append(f'  <cf:conceptName xlink:type="resource" xlink:label="cf_{localName}">'
                         f'<cf:concept><cf:qname>{prefix}:{localName}</cf:qname></cf:concept></cf:conceptName>\n')
        for to in (f"cf_{localName}", f"pf_{offsetName(offset)}", "acf_unit"):
            parts.append(f'  <variable:variableFilterArc xlink:type="arc" xlink:arcrole="http://xbrl.org/arcrole/2008/variable-filter" '
                         f'xlink:from="v_{varName}" xlink:to="{to}" complement="false" cover="true"/>\n')

    nsDecls = "".join(f'\n  xmlns:{p}="{ns}"' for ns, p in namespaces.items())
    doc = f'''<?xml version="1.0" encoding="utf-8"?>
<!-- CDR edits translated to XBRL Formula 1.0 by the Arelle cdrFormula plug-in -->
<link:linkbase
  xmlns:link="http://www.xbrl.org/2003/linkbase"
  xmlns:xlink="http://www.w3.org/1999/xlink"
  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
  xmlns:xs="http://www.w3.org/2001/XMLSchema"
  xmlns:xbrli="http://www.xbrl.org/2003/instance"
  xmlns:generic="http://xbrl.org/2008/generic"
  xmlns:variable="http://xbrl.org/2008/variable"
  xmlns:va="http://xbrl.org/2008/assertion/value"
  xmlns:cf="http://xbrl.org/2008/filter/concept"
  xmlns:pf="http://xbrl.org/2008/filter/period"
  xmlns:acf="http://xbrl.org/2010/filter/aspect-cover"
  xmlns:xfi="http://www.xbrl.org/2008/function/instance"
  xmlns:cdr="{CDR_XF_NS}"{nsDecls}
  xsi:schemaLocation="http://www.xbrl.org/2003/linkbase http://www.xbrl.org/2003/xbrl-linkbase-2003-12-31.xsd
    http://xbrl.org/2008/generic http://www.xbrl.org/2008/generic-link.xsd
    http://xbrl.org/2008/variable http://www.xbrl.org/2008/variable.xsd
    http://xbrl.org/2008/assertion/value http://www.xbrl.org/2008/value-assertion.xsd
    http://xbrl.org/2008/filter/concept http://www.xbrl.org/2008/concept-filter.xsd
    http://xbrl.org/2008/filter/period http://www.xbrl.org/2008/period-filter.xsd
    http://xbrl.org/2010/filter/aspect-cover http://www.xbrl.org/2010/aspect-cover-filter.xsd">
  <link:roleRef roleURI="http://www.xbrl.org/2008/role/link" xlink:type="simple" xlink:href="http://www.xbrl.org/2008/generic-link.xsd#standard-link-role"/>
  <link:arcroleRef arcroleURI="http://xbrl.org/arcrole/2008/variable-set" xlink:type="simple" xlink:href="http://www.xbrl.org/2008/variable.xsd#variable-set"/>
  <link:arcroleRef arcroleURI="http://xbrl.org/arcrole/2008/variable-filter" xlink:type="simple" xlink:href="http://www.xbrl.org/2008/variable.xsd#variable-filter"/>
  <generic:link xlink:type="extended" xlink:role="http://www.xbrl.org/2008/role/link">
{"".join(parts)}{"".join(assertions)}{"".join(arcs)}  </generic:link>
</link:linkbase>
'''
    return doc, skipped

