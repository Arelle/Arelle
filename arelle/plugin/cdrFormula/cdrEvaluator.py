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

These semantics are working decisions, taken from the published data rather than from a specification
that states them: with strict NULL, published, accepted Call Reports pass the edits that apply to their
form, whereas with Kleene logic form-guarded edits fail on reports of the other forms (R0130.2035,
guarded by RCON2170, failed on 24 of the 81 FFIEC 031 reports of 2026-09-30, which report RCFD2170).

The reasons a NULL can record (EvaluationContext.null):
  item not on form             a current-period item that is not in the form's presentation linkbase
  item on form not reported    a current-period item on the form, with no fact
  missing fact                 a current-period item with no fact, when the form's items are not known
  missing prior-period fact    an item with no fact at a prior period end that was loaded
  prior period not loaded      an item at a prior period end for which no instance was loaded
  nil fact                     a nil fact
  division by zero

To add a function, write it as f(node, ctx) -> value, evaluating its own arguments (so that it decides
how NULL arguments count), and add it to FUNCTIONS under its lower-case name.  Translating it to XBRL
formula is a separate step (cdrXbrlFormula._Translator.call); an edit using a function the translator
lacks is reported as not translated.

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
    if unit == "Z":
        # UBPR only (one formula, uc:UBPRD237 = uc:UBPR4635[-P1Z]); taken as the December year end
        # n years back.  Checked against published UBPR values.
        return datetime.date(reportDate.year + n, 12, 31)
    raise CdrEvaluationError(f"unsupported period offset unit {offset}")


class FactSource:
    """Facts by (concept local name, period end date).  The validator fills one from the loaded
    instance and, optionally, from instances of prior periods of the same institution.
    Local names are matched without regard to case: published formulas write cc:RCONj473 and
    uc:UBPRd304 for the concepts RCONJ473 and UBPRD304."""

    def __init__(self) -> None:
        self.values: dict[tuple[str, datetime.date], Any] = {}

    def add(self, localName: str, endDate: datetime.date, value: Any) -> None:
        self.values.setdefault((localName.upper(), endDate), value)

    def get(self, localName: str, endDate: datetime.date) -> tuple[bool, Any]:
        key = (localName.upper(), endDate)
        if key in self.values:
            return True, self.values[key]
        return False, None


class FormulaFactSource(FactSource):
    """Facts, except that concepts with a formula (UBPR ratio formulas) are computed from it: at the
    report date, and at earlier period ends in deriveDates (those for which source data is loaded).
    A computed NULL falls back to the reported value.  Values are memoized per (concept, date).
    This is how the UBPR is produced: published UBPR values agree with values computed this way from
    unrounded Call Report inputs (99.75% of 7.9 million comparisons, 2026-09-30)."""

    def __init__(self, formulas: dict[str, Node]):
        super().__init__()
        self.formulas = {k.upper(): v for k, v in formulas.items()}
        self.memo: dict[tuple[str, datetime.date], Any] = {}
        self.active: set[tuple[str, datetime.date]] = set()
        self.contexts: dict[datetime.date, EvaluationContext] = {}
        self.reportDate: datetime.date | None = None
        self.deriveDates: set[datetime.date] = set()
        self.allDates: set[datetime.date] = set()

    def contextFor(self, date: datetime.date) -> EvaluationContext:
        if date not in self.contexts:
            self.contexts[date] = EvaluationContext(self, date, {d for d in self.allDates if d < date})
        return self.contexts[date]

    def computed(self, localName: str, endDate: datetime.date) -> Any:
        key = (localName.upper(), endDate)
        if key not in self.memo:
            self.active.add(key)
            ctx = self.contextFor(endDate)
            saved = (ctx.nullReasons.copy(), list(ctx.missingFacts))
            try:
                v = evaluate(self.formulas[key[0]], ctx)
            except (CdrEvaluationError, ArithmeticError, ValueError, TypeError):
                v = None
            ctx.nullReasons, ctx.missingFacts = saved
            self.active.discard(key)
            self.memo[key] = v
        return self.memo[key]

    def get(self, localName: str, endDate: datetime.date) -> tuple[bool, Any]:
        key = (localName.upper(), endDate)
        if key[0] in self.formulas and key not in self.active and (
                endDate == self.reportDate or endDate in self.deriveDates):
            v = self.computed(localName, endDate)
            if v is not None:
                return True, v
        return super().get(localName, endDate)


def agreesWithReported(computed: Any, reported: Any, decimals: str | None) -> bool:
    """Whether a computed value agrees with a reported one at the reported precision.  Published UBPR
    values are truncated rather than rounded, and computed in binary floating point (an exact 100 can
    be published as 99.99), so rounding or truncation, with 1e-9 slack either way, agree."""
    if computed is None or reported is None:
        return computed is reported
    if isinstance(computed, datetime.date) or isinstance(reported, datetime.date):
        return _toDate(computed) == _toDate(reported)
    if isinstance(reported, Decimal) and not isinstance(computed, (str, bool)):
        c = _toNumber(computed)
        if c is None:
            return False
        unit = Decimal(1).scaleb(-int(decimals)) if decimals not in (None, "INF") else Decimal("1e-6")
        if abs(c - reported) <= unit / 2 + Decimal("1e-9"):
            return True
        slack = Decimal("1e-9")
        return any((c + d).quantize(unit, rounding=ROUND_DOWN) == reported for d in (slack, -slack))
    return _str(computed).strip() == _str(reported).strip()


class EvaluationContext:
    """What an expression is evaluated against: the facts, the report date (P0) that period offsets are
    counted back from, and the period ends for which prior-period facts were loaded.  It also collects,
    per evaluation, the reasons for NULLs (nullReasons) and the fact references that found no fact
    (missingFacts); reset() clears them before each edit."""

    def __init__(self, facts: FactSource, reportDate: datetime.date, priorDates: set[datetime.date] | None = None,
                 formConcepts: set[str] | None = None):
        self.facts = facts
        # upper-cased local names of the items on the form (presentation), if known
        self.formConcepts = {c.upper() for c in formConcepts} if formConcepts is not None else None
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
        return bool(a == b)
    if op == "<>":
        return bool(a != b)
    if op == "<":
        return bool(a < b)
    if op == "<=":
        return bool(a <= b)
    if op == ">":
        return bool(a > b)
    if op == ">=":
        return bool(a >= b)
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
    """The value of a parsed expression: Decimal, str, bool, datetime.date, or None for NULL.  An edit
    passes on True, fails on False and is not decided on None.  Raises CdrEvaluationError for an
    unknown function, name or period offset, a wrong number of arguments, or an operand of the wrong
    type (e.g. a string used as a number)."""
    if isinstance(node, Literal):
        return node.value
    if isinstance(node, FactRef):
        endDate = offsetDate(ctx.reportDate, node.offset)
        found, value = ctx.facts.get(node.localName, endDate)
        if not found:
            if endDate == ctx.reportDate:
                if ctx.formConcepts is None:
                    ctx.null("missing fact")
                elif node.localName.upper() in ctx.formConcepts:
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
    if isinstance(node, Binary):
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
    if isinstance(node, Unary):
        v = evaluate(node.expr, ctx)
        if node.op == "not":
            v = _truthy(v)
            return None if v is None else not v
        v = _toNumber(v)
        if v is None:
            return None
        return -v if node.op == "-" else v
    if isinstance(node, Call):
        fn = FUNCTIONS.get(node.name)
        if fn is None:
            raise CdrEvaluationError(f"unsupported function {node.name}", node)
        return fn(node, ctx)
    if isinstance(node, Name):
        if node.name == "context.period.enddate":
            return ctx.reportDate
        if node.name == "ann":
            return annualizationFactor(ctx)
        raise CdrEvaluationError(f"unknown name {node.name}", node)
    if isinstance(node, ConceptRef):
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


def _fMinMax(pick: Callable[[list[Decimal]], Decimal]) -> Callable[[Call, EvaluationContext], Any]:
    def f(node: Call, ctx: EvaluationContext) -> Any:
        vals = [_toNumber(v) for v in _args(node, ctx)]
        numbers = [v for v in vals if v is not None]
        if len(numbers) < len(vals):
            return None
        return pick(numbers)
    return f


def _digits(vals: list[Any]) -> int:
    d = _toNumber(vals[1]) if len(vals) > 1 else None
    return int(d) if d is not None else 0


def _fTruncate(node: Call, ctx: EvaluationContext) -> Any:
    vals = _args(node, ctx)
    v = _toNumber(vals[0])
    digits = _digits(vals)
    if v is None:
        return None
    return v.quantize(Decimal(1).scaleb(-digits), rounding=ROUND_DOWN)


def _fRound(node: Call, ctx: EvaluationContext) -> Any:
    vals = _args(node, ctx)
    v = _toNumber(vals[0])
    digits = _digits(vals)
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
    # UBPR functions are added below
}


# UBPR functions (UBPR User's Guide, Technical Information, "Mathematical Calculation Used").  The guide
# describes them in words; the arithmetic below is checked against published UBPR values.

def annualizationFactor(ctx: EvaluationContext) -> Decimal:
    """Year-to-date amounts are annualized by 12 / months elapsed in the calendar year."""
    return Decimal(12) / Decimal(ctx.reportDate.month)


def _ratio(node: Call, ctx: EvaluationContext, scale: int, annualize: bool) -> Any:
    a, b = (_toNumber(v) for v in _args(node, ctx, 2))
    if a is None or b is None:
        return None
    if b == 0:
        return ctx.null("division by zero")
    r = a / b * scale
    return r * annualizationFactor(ctx) if annualize else r


def _conceptArg(node: Call, i: int = 0) -> str:
    arg = node.args[i] if i < len(node.args) else None
    if isinstance(arg, ConceptRef):
        return arg.localName
    if isinstance(arg, FactRef):
        return arg.localName
    raise CdrEvaluationError(f"{node.name} argument {i + 1} must be a concept such as #uc:UBPR4010", node)


def _valueAt(ctx: EvaluationContext, localName: str, endDate: datetime.date) -> Any:
    found, value = ctx.facts.get(localName, endDate)
    if not found:
        if endDate == ctx.reportDate:
            ctx.null("missing fact")
        elif endDate in ctx.priorDates:
            ctx.null("missing prior-period fact")
        else:
            ctx.null("prior period not loaded")
        ctx.missingFacts.append(f"{localName}[{endDate.isoformat()}]")
        return None
    return _toNumber(value)


def _change(unit: str, signAdjusted: bool) -> Callable[[Call, EvaluationContext], Any]:
    """Percent change of a concept from n quarters (Q) or years (Y) back to the current period.
    Sign adjusted divides by the absolute prior value, so that a rise reads as positive."""
    def f(node: Call, ctx: EvaluationContext) -> Any:
        if len(node.args) != 2:
            raise CdrEvaluationError(f"{node.name} takes 2 arguments", node)
        name = _conceptArg(node)
        n = _toNumber(evaluate(node.args[1], ctx))
        if n is None:
            return None
        cur = _valueAt(ctx, name, ctx.reportDate)
        prior = _valueAt(ctx, name, offsetDate(ctx.reportDate, f"-P{int(n)}{unit}"))
        if cur is None or prior is None:
            return None
        if prior == 0:
            return ctx.null("division by zero")
        return (cur - prior) / (abs(prior) if signAdjusted else prior) * 100
    return f


def _averageWindow(kind: str) -> Callable[[Call, EvaluationContext], Any]:
    """CAVG02X: current and the prior quarter if in the same calendar year; CAVG04X: the quarters of the
    current calendar year to date; CAVG05X: those and the prior December.  Averages the quarters that
    have a value; NULL if the current quarter has none."""
    def f(node: Call, ctx: EvaluationContext) -> Any:
        name = _conceptArg(node)
        q = (ctx.reportDate.month - 1) // 3 + 1  # quarter of the year, 1..4
        count = {"2": min(q, 2), "4": q, "5": q + 1}[kind]
        values = []
        for i in range(count):
            v = _valueAt(ctx, name, offsetDate(ctx.reportDate, f"-P{i}Q"))
            if i == 0 and v is None:
                return None
            if v is not None:
                values.append(v)
        return sum(values) / len(values)
    return f


def _fDateDiff(node: Call, ctx: EvaluationContext) -> Any:
    interval, d1, d2 = _args(node, ctx, 3)
    d1, d2 = _toDate(d1), _toDate(d2)
    if interval is None or d1 is None or d2 is None:
        return None
    if d1 > d2:
        return Decimal(-1)
    interval = _str(interval).upper()
    if interval == "DAY":
        return Decimal((d2 - d1).days)
    months = (d2.year - d1.year) * 12 + d2.month - d1.month
    if interval == "QTR":
        return Decimal(months // 3)
    if interval == "YEAR":
        return Decimal(months // 12)
    raise CdrEvaluationError(f"datediff interval {interval}", node)


FUNCTIONS.update({
    "pct": lambda node, ctx: _ratio(node, ctx, 1, False),
    "pctann": lambda node, ctx: _ratio(node, ctx, 1, True),
    "pctof": lambda node, ctx: _ratio(node, ctx, 100, False),
    "pctofann": lambda node, ctx: _ratio(node, ctx, 100, True),
    "changeqi": _change("Q", False),
    "changeqa": _change("Q", True),
    "changeyi": _change("Y", False),
    "changeya": _change("Y", True),
    "cavg02x": _averageWindow("2"),
    "cavg04x": _averageWindow("4"),
    "cavg05x": _averageWindow("5"),
    "datediff": _fDateDiff,
})


def toMessageText(value: Any) -> str:
    """A value as message text: NULL as the empty string, TRUE or FALSE, numbers in fixed point without
    trailing zeros, dates in ISO form."""
    return _str(value)
