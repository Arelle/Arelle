"""
Evaluator for FFIEC CDR formula expressions (see cdrParser for the grammar).

Values are Decimal, str, bool, datetime.date or None.  None is NULL: a fact that is not reported,
or a result that cannot be computed.  Each NULL that arises from the data records a reason in
EvaluationContext.nullReasons, so that an edit whose outcome is unknown can say why.

NULL propagates through arithmetic, comparison, And, Or and If conditions (EvaluationContext.logic
"strict", the default: an edit that refers to an item not reported is not decided, which the CDR edits'
form guards such as "And cc:RCON2170[P0] >= 0" rely on).  The alternative "kleene" logic takes
False And NULL = False and True Or NULL = True.  Concatenation treats NULL as the empty string.
ExistingOf, ExistsNonEmpty, ExistsNonNil and IsNil test for NULL without propagating it.

See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

import calendar
import datetime
import re
from collections import Counter
from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP
from typing import Any, Callable

from .cdrParser import Binary, Call, ConceptRef, FactRef, Literal, Name, Node, Unary


class CdrEvaluationError(Exception):
    def __init__(self, message: str, node: Node | None = None):
        self.message = message
        self.node = node
        super().__init__(message)


_OFFSET_RE = re.compile(r"^(-?)P(\d+)([A-Za-z]?)(?:/(-?)(\d+)-(\d+|end))?$")


def monthEnd(year: int, month: int) -> datetime.date:
    return datetime.date(year, month, calendar.monthrange(year, month)[1])


def offsetDate(reportDate: datetime.date, offset: str | None) -> datetime.date:
    """Resolve a CDR period offset such as P0, -P1Q, -P1Y or -P1Y/-06-end against the report date.
    Quarter and year offsets land on month ends (Call Report periods are quarter ends)."""
    if offset is None:
        return reportDate
    m = _OFFSET_RE.match(offset)
    if m is None:
        raise CdrEvaluationError(f"unrecognized period offset {offset}")
    sign, n, unit, _monthSign, month, day = m.groups()
    n = int(n) * (-1 if sign else 1)
    unit = unit.upper()
    if n == 0 and not month:
        return reportDate
    if unit in ("Q", "M", "Y"):
        months = n * {"Q": 3, "M": 1, "Y": 12}[unit]
        total = reportDate.year * 12 + (reportDate.month - 1) + months
        year, mon = divmod(total, 12)
        mon += 1
        if month:
            mon = int(month)
        if day and day != "end":
            return datetime.date(year, mon, int(day))
        return monthEnd(year, mon)
    if unit == "D":
        return reportDate + datetime.timedelta(days=n)
    raise CdrEvaluationError(f"unsupported period offset unit {offset}")


class FactSource:
    """Facts by (concept local name, period end date).  The validator fills one from the loaded
    instance and, optionally, from instances of prior periods of the same institution."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, datetime.date], Any] = {}

    def add(self, localName: str, endDate: datetime.date, value: Any) -> None:
        self.values.setdefault((localName, endDate), value)

    def get(self, localName: str, endDate: datetime.date) -> tuple[bool, Any]:
        key = (localName, endDate)
        if key in self.values:
            return True, self.values[key]
        return False, None


class EvaluationContext:
    def __init__(self, facts: FactSource, reportDate: datetime.date, priorDates: set[datetime.date] | None = None,
                 formConcepts: set[str] | None = None):
        self.facts = facts
        self.formConcepts = formConcepts  # local names of the items on the form (presentation), if known
        # "strict": NULL in any And/Or operand makes the result NULL, so an edit that refers to an item
        # not reported is not decided (CDR edits rely on this: "... And cc:RCON2170[P0] >= 0" limits an
        # edit to forms that report RCON2170).  "kleene": False And NULL = False, True Or NULL = True.
        self.logic = "strict"
        self.reportDate = reportDate
        self.priorDates = priorDates or set()  # period ends for which prior-period facts were loaded
        self.nullReasons: Counter[str] = Counter()
        self.missingFacts: list[str] = []

    def reset(self) -> None:
        self.nullReasons = Counter()
        self.missingFacts = []

    def null(self, reason: str) -> None:
        self.nullReasons[reason] += 1
        return None


def _toNumber(v: Any) -> Decimal | None:
    if v is None:
        return None
    if isinstance(v, bool):
        return Decimal(1 if v else 0)
    if isinstance(v, Decimal):
        return v
    if isinstance(v, int):
        return Decimal(v)
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, str):
        try:
            return Decimal(v.strip())
        except InvalidOperation:
            raise CdrEvaluationError(f"string {v!r} used as a number")
    raise CdrEvaluationError(f"value {v!r} used as a number")


def _toDate(v: Any) -> datetime.date | None:
    if isinstance(v, datetime.datetime):
        return v.date()
    if isinstance(v, datetime.date):
        return v
    if isinstance(v, str):
        try:
            return datetime.date.fromisoformat(v.strip()[:10])
        except ValueError:
            return None
    if isinstance(v, Decimal) and v == v.to_integral_value() and 10000101 <= v <= 99991231:
        n = int(v)  # yyyymmdd, as in RCON9999
        try:
            return datetime.date(n // 10000, n // 100 % 100, n % 100)
        except ValueError:
            return None
    return None


def _str(v: Any) -> str:
    if v is None:
        return ""
    if isinstance(v, bool):
        return "TRUE" if v else "FALSE"
    if isinstance(v, Decimal):
        s = format(v, "f")
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        return s
    if isinstance(v, datetime.date):
        return v.isoformat()
    return str(v)


def _compare(op: str, a: Any, b: Any) -> bool | None:
    if a is None or b is None:
        return None
    # bring the operands to a common type
    if isinstance(a, datetime.date) or isinstance(b, datetime.date):
        a, b = _toDate(a), _toDate(b)
        if a is None or b is None:
            raise CdrEvaluationError("date compared with a value that is not a date")
    elif isinstance(a, str) and isinstance(b, str):
        pass
    elif isinstance(a, bool) and isinstance(b, bool):
        pass
    elif isinstance(a, str) or isinstance(b, str):
        # number or boolean against string: compare as numbers when the string is numeric
        try:
            a, b = _toNumber(a), _toNumber(b)
        except CdrEvaluationError:
            a, b = _str(a), _str(b)
    else:
        a, b = _toNumber(a), _toNumber(b)
    if op == "=":
        return a == b
    if op == "<>":
        return a != b
    if op == "<":
        return a < b
    if op == "<=":
        return a <= b
    if op == ">":
        return a > b
    if op == ">=":
        return a >= b
    raise CdrEvaluationError(f"unknown comparison {op}")


def _truthy(v: Any) -> bool | None:
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, Decimal):
        return v != 0
    if isinstance(v, str):
        s = v.strip().lower()
        if s in ("true", "1"):
            return True
        if s in ("false", "0", ""):
            return False
    raise CdrEvaluationError(f"value {v!r} used as a condition")


def evaluate(node: Node, ctx: EvaluationContext) -> Any:
    t = type(node)
    if t is Literal:
        return node.value
    if t is FactRef:
        endDate = offsetDate(ctx.reportDate, node.offset)
        found, value = ctx.facts.get(node.localName, endDate)
        if not found:
            if endDate == ctx.reportDate:
                if ctx.formConcepts is None:
                    ctx.null("missing fact")
                elif node.localName in ctx.formConcepts:
                    ctx.null("item on form not reported")
                else:
                    ctx.null("item not on form")
            elif endDate in ctx.priorDates:
                ctx.null("missing prior-period fact")
            else:
                ctx.null("prior period not loaded")
            ctx.missingFacts.append(f"{node.localName}[{node.offset}]")
            return None
        if value is None:
            ctx.null("nil fact")
        return value
    if t is Binary:
        op = node.op
        if op in ("and", "or", "xor"):
            left = _truthy(evaluate(node.left, ctx))
            if ctx.logic == "kleene":
                if (op == "and" and left is False) or (op == "or" and left is True):
                    return left
                right = _truthy(evaluate(node.right, ctx))
                if (op == "and" and right is False) or (op == "or" and right is True):
                    return right
                if left is None or right is None:
                    return None
            else:  # strict: an edit with a missing operand anywhere is not decided
                right = _truthy(evaluate(node.right, ctx))
                if left is None or right is None:
                    return None
            if op == "and":
                return left and right
            if op == "or":
                return left or right
            return left != right
        left = evaluate(node.left, ctx)
        right = evaluate(node.right, ctx)
        if op == "&":
            return _str(left) + _str(right)
        if op in ("=", "<>", "<", "<=", ">", ">="):
            return _compare(op, left, right)
        a, b = _toNumber(left), _toNumber(right)
        if a is None or b is None:
            return None
        if op == "+":
            return a + b
        if op == "-":
            return a - b
        if op == "*":
            return a * b
        if op == "/":
            if b == 0:
                return ctx.null("division by zero")
            return a / b
        if op == "^":
            return a ** b
        raise CdrEvaluationError(f"unknown operator {op}", node)
    if t is Unary:
        v = evaluate(node.expr, ctx)
        if node.op == "not":
            v = _truthy(v)
            return None if v is None else not v
        v = _toNumber(v)
        if v is None:
            return None
        return -v if node.op == "-" else v
    if t is Call:
        fn = FUNCTIONS.get(node.name)
        if fn is None:
            raise CdrEvaluationError(f"unsupported function {node.name}", node)
        return fn(node, ctx)
    if t is Name:
        if node.name == "context.period.enddate":
            return ctx.reportDate
        raise CdrEvaluationError(f"unknown name {node.name}", node)
    if t is ConceptRef:
        raise CdrEvaluationError("concept reference outside a function that takes one", node)
    raise CdrEvaluationError(f"cannot evaluate {node!r}", node)


# functions: each takes the Call node and the context, and evaluates its own arguments

def _args(node: Call, ctx: EvaluationContext, n: int | None = None) -> list[Any]:
    if n is not None and len(node.args) != n:
        raise CdrEvaluationError(f"{node.name} takes {n} arguments, {len(node.args)} given", node)
    return [evaluate(a, ctx) for a in node.args]


def _fIf(node: Call, ctx: EvaluationContext) -> Any:
    if len(node.args) != 3:
        raise CdrEvaluationError(f"if takes 3 arguments, {len(node.args)} given", node)
    cond = _truthy(evaluate(node.args[0], ctx))
    if cond is None:
        return None
    return evaluate(node.args[1] if cond else node.args[2], ctx)


def _fExistingOf(node: Call, ctx: EvaluationContext) -> Any:
    # the first argument that has a value; the NULL reasons of skipped arguments do not count
    saved = ctx.nullReasons.copy()
    savedMissing = list(ctx.missingFacts)
    for a in node.args:
        v = evaluate(a, ctx)
        if v is not None:
            ctx.nullReasons, ctx.missingFacts = saved, savedMissing
            return v
    return None


def _fExistsNonEmpty(node: Call, ctx: EvaluationContext) -> bool:
    saved = ctx.nullReasons.copy()
    savedMissing = list(ctx.missingFacts)
    (v,) = _args(node, ctx, 1)
    ctx.nullReasons, ctx.missingFacts = saved, savedMissing
    return v is not None and not (isinstance(v, str) and v.strip() == "")


def _fExistsNonNil(node: Call, ctx: EvaluationContext) -> bool:
    saved = ctx.nullReasons.copy()
    savedMissing = list(ctx.missingFacts)
    (v,) = _args(node, ctx, 1)
    ctx.nullReasons, ctx.missingFacts = saved, savedMissing
    return v is not None


def _fIsNil(node: Call, ctx: EvaluationContext) -> bool:
    return not _fExistsNonNil(node, ctx)


def _datePart(part: str) -> Callable[[Call, EvaluationContext], Any]:
    def f(node: Call, ctx: EvaluationContext) -> Any:
        (v,) = _args(node, ctx, 1)
        if v is None:
            return None
        d = _toDate(v)
        if d is None:
            raise CdrEvaluationError(f"{node.name} of a value that is not a date: {v!r}", node)
        return Decimal(getattr(d, part))
    return f


def _fMinMax(pick: Callable) -> Callable[[Call, EvaluationContext], Any]:
    def f(node: Call, ctx: EvaluationContext) -> Any:
        vals = [_toNumber(v) for v in _args(node, ctx)]
        if any(v is None for v in vals):
            return None
        return pick(vals)
    return f


def _fTruncate(node: Call, ctx: EvaluationContext) -> Any:
    vals = _args(node, ctx)
    v = _toNumber(vals[0])
    digits = int(_toNumber(vals[1])) if len(vals) > 1 and vals[1] is not None else 0
    if v is None:
        return None
    return v.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_DOWN)


def _fRound(node: Call, ctx: EvaluationContext) -> Any:
    vals = _args(node, ctx)
    v = _toNumber(vals[0])
    digits = int(_toNumber(vals[1])) if len(vals) > 1 and vals[1] is not None else 0
    if v is None:
        return None
    return v.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)


def _fAbs(node: Call, ctx: EvaluationContext) -> Any:
    (v,) = _args(node, ctx, 1)
    v = _toNumber(v)
    return None if v is None else abs(v)


def _fLen(node: Call, ctx: EvaluationContext) -> Any:
    (v,) = _args(node, ctx, 1)
    return None if v is None else Decimal(len(_str(v)))


def _fUpper(node: Call, ctx: EvaluationContext) -> Any:
    (v,) = _args(node, ctx, 1)
    return None if v is None else _str(v).upper()


def _fLower(node: Call, ctx: EvaluationContext) -> Any:
    (v,) = _args(node, ctx, 1)
    return None if v is None else _str(v).lower()


def _fIn(node: Call, ctx: EvaluationContext) -> Any:
    vals = _args(node, ctx)
    if not vals:
        raise CdrEvaluationError("in takes at least one argument", node)
    x, choices = vals[0], vals[1:]
    if x is None:
        return None
    return any(_compare("=", x, c) for c in choices if c is not None)


def _fIntToString(node: Call, ctx: EvaluationContext) -> Any:
    (v,) = _args(node, ctx, 1)
    v = _toNumber(v)
    return None if v is None else str(int(v))


def _fNot(node: Call, ctx: EvaluationContext) -> Any:
    (v,) = _args(node, ctx, 1)
    v = _truthy(v)
    return None if v is None else not v


FUNCTIONS: dict[str, Callable[[Call, EvaluationContext], Any]] = {
    "if": _fIf,
    "existingof": _fExistingOf,
    "existsnonempty": _fExistsNonEmpty,
    "existsnonnil": _fExistsNonNil,
    "isnil": _fIsNil,
    "yearof": _datePart("year"),
    "monthof": _datePart("month"),
    "dayof": _datePart("day"),
    "min": _fMinMax(min),
    "max": _fMinMax(max),
    "truncate": _fTruncate,
    "trunc": _fTruncate,
    "round": _fRound,
    "abs": _fAbs,
    "len": _fLen,
    "upper": _fUpper,
    "lower": _fLower,
    "in": _fIn,
    "inttostring": _fIntToString,
    "not": _fNot,
    # UBPR functions (pctof, pctofann, pct, pctann, changeqi, changeyi, changeqa, changeya,
    # cavg04x, cavg05x) await their definitions from the UBPR User's Guide, Technical Information.
}


def toMessageText(value: Any) -> str:
    return _str(value)
