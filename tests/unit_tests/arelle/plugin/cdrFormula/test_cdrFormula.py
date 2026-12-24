import datetime
from decimal import Decimal

import pytest

from arelle.plugin.cdrFormula.cdrEvaluator import (
    CdrEvaluationError,
    EvaluationContext,
    FactSource,
    FormulaFactSource,
    agreesWithReported,
    evaluate,
    offsetDate,
)
from arelle.plugin.cdrFormula.cdrParser import Binary, Call, CdrSyntaxError, FactRef, parse

Q3 = datetime.date(2026, 9, 30)


def ctxWith(facts: dict, reportDate=Q3, priorDates=(), formConcepts=None, logic="strict") -> EvaluationContext:
    src = FactSource()
    for (name, date), value in facts.items():
        src.add(name, date, value)
    ctx = EvaluationContext(src, reportDate, set(priorDates), formConcepts)
    ctx.logic = logic
    return ctx


def run(expr: str, facts: dict | None = None, **kw):
    return evaluate(parse(expr), ctxWith(facts or {}, **kw))


class TestParser:
    def test_fact_reference_with_offsets(self):
        node = parse("cc:RCON2170[-P1Y/-06-end]")
        assert isinstance(node, FactRef)
        assert (node.prefix, node.localName, node.offset) == ("cc", "RCON2170", "-P1Y/-06-end")

    def test_keywords_and_functions_case_insensitive(self):
        node = parse("IF(a:B[P0] = 1 AND a:C[P0] = 2, TRUE, false)")
        assert isinstance(node, Call) and node.name == "if"
        assert isinstance(node.args[0], Binary) and node.args[0].op == "and"

    def test_and_followed_by_parenthesis_is_an_operator(self):
        node = parse("a:B[P0] >= 0 And (a:C[P0] >= 0)")
        assert isinstance(node, Binary) and node.op == "and"

    @pytest.mark.parametrize("source, op", [
        ("a:B[P0] < = 3", "<="), ("a:B[P0] > = 3", ">="), ("a:B[P0] = > 3", ">="),
        ("a:B[P0] =< 3", "<="), ("a:B[P0] < > 3", "<>"), ("a:B[P0] != 3", "<>"),
    ])
    def test_published_comparison_spellings(self, source, op):
        assert parse(source).op == op

    def test_concatenation_binds_looser_than_addition(self):
        node = parse("'total = ' & a:B[P0] + a:C[P0]")
        assert node.op == "&" and node.right.op == "+"

    def test_double_quoted_and_doubled_quotes(self):
        assert parse('"FFIEC031"').value == "FFIEC031"
        assert parse("'it''s'").value == "it's"

    @pytest.mark.parametrize("source", [
        "cc:RIADB493[P0] + UnknownTerm:cc:RIADB494",  # 2001 taxonomy
        "cc:RCFD3507[P0] = 0 If(1, 2, 3)",  # 2006 taxonomy, missing operator
        "(a:B[P0]",
    ])
    def test_syntax_errors(self, source):
        with pytest.raises(CdrSyntaxError):
            parse(source)


class TestPeriodOffsets:
    @pytest.mark.parametrize("offset, expected", [
        ("P0", Q3), (None, Q3),
        ("-P1Q", datetime.date(2026, 6, 30)), ("-P3Q", datetime.date(2025, 12, 31)),
        ("-P1Y", datetime.date(2025, 9, 30)),
        ("-P1Y/-12-end", datetime.date(2025, 12, 31)), ("-P1Y/-06-end", datetime.date(2025, 6, 30)),
        ("-P1Z", datetime.date(2025, 12, 31)),
    ])
    def test_offset_date(self, offset, expected):
        assert offsetDate(Q3, offset) == expected

    def test_unknown_offset(self):
        with pytest.raises(CdrEvaluationError):
            offsetDate(Q3, "-P1X")


class TestEvaluation:
    def test_edit_passes_and_fails(self):
        facts = {("RCON2170", Q3): Decimal(100), ("RCON2948", Q3): Decimal(60), ("RCON3210", Q3): Decimal(40)}
        assert run("cc:RCON2170[P0] - (cc:RCON2948[P0] + cc:RCON3210[P0]) = 0", facts) is True
        assert run("cc:RCON2170[P0] = cc:RCON2948[P0]", facts) is False

    def test_strict_null_leaves_edit_undecided(self):
        # the 041/051 form guard: RCON2170 is absent from 031 reports, so the edit must not fail there
        facts = {("RIAD4107", Q3): Decimal(10), ("RIAD4010", Q3): Decimal(9)}
        expr = "(cc:RIAD4107[P0] - cc:RIAD4010[P0] <= 0) And cc:RCON2170[P0] >= 0"
        assert run(expr, facts) is None
        assert run(expr, facts, logic="kleene") is False

    def test_null_reasons(self):
        ctx = ctxWith({}, priorDates={datetime.date(2026, 6, 30)}, formConcepts={"RCON2170"})
        evaluate(parse("cc:RCON2170[P0] + cc:RCFD2170[P0] + cc:RCON2170[-P1Q] + cc:RCON2170[-P4Q]"), ctx)
        assert set(ctx.nullReasons) == {"item on form not reported", "item not on form",
                                        "missing prior-period fact", "prior period not loaded"}

    def test_existingof_and_exists_do_not_propagate_null(self):
        facts = {("RCONB", Q3): Decimal(5)}
        assert run("ExistingOf(cc:RCONA[P0], cc:RCONB[P0]) = 5", facts) is True
        assert run("ExistingOf(cc:RCONA[P0], 0) = 0", facts) is True
        assert run("ExistsNonEmpty(cc:RCONA[P0])", facts) is False
        assert run("If(ExistsNonEmpty(cc:RCONA[-P1Q]), cc:RCONA[P0] = 1, TRUE)", facts) is True

    def test_concept_names_ignore_case(self):
        assert run("cc:RCONj473[P0] = 7", {("RCONJ473", Q3): Decimal(7)}) is True

    def test_strings_dates_and_booleans(self):
        facts = {("RCONC752", Q3): "FFIEC041", ("RCONN256", Q3): False, ("RCON9999", Q3): Decimal(20260930)}
        assert run('cc:RCONC752[P0] = "FFIEC041"', facts) is True
        assert run("cc:RCONN256[P0] = FALSE", facts) is True
        assert run("cc:RCON9999[P0] = YearOf(Context.Period.EndDate)*10000 + MonthOf(Context.Period.EndDate)*100 "
                   "+ DayOf(Context.Period.EndDate)", facts) is True
        assert run("Upper('abc') = 'ABC' And Len('abcd') = 4 And Truncate(-2.7) = -2", facts) is True

    def test_message_concatenation_renders_null_as_empty(self):
        assert run("'Prior = $' & cc:RCONX[-P1Q] & '; current'", {}) == "Prior = $; current"

    def test_division_by_zero_is_null(self):
        ctx = ctxWith({("A", Q3): Decimal(1), ("B", Q3): Decimal(0)})
        assert evaluate(parse("x:A[P0] / x:B[P0]"), ctx) is None
        assert "division by zero" in ctx.nullReasons


class TestUbprFunctions:
    def test_percent_functions_and_annualization(self):
        facts = {("A", Q3): Decimal(30), ("B", Q3): Decimal(120)}
        assert run("PCT(uc:A[P0], uc:B[P0])", facts) == Decimal("0.25")
        assert run("PCTOF(uc:A[P0], uc:B[P0])", facts) == Decimal(25)
        assert abs(run("PCTOFANN(uc:A[P0], uc:B[P0])", facts) - Decimal(100) / 3) < Decimal("1e-20")  # 9 months: ANN = 12/9
        assert abs(run("uc:A[P0] * ANN", facts) - 40) < Decimal("1e-20")

    def test_change_functions(self):
        facts = {("A", Q3): Decimal(110), ("A", datetime.date(2026, 6, 30)): Decimal(100),
                 ("A", datetime.date(2025, 9, 30)): Decimal(-50)}
        assert run("CHANGEQI(#uc:A, 1)", facts) == Decimal(10)
        assert run("CHANGEYI(#uc:A, 1)", facts) == Decimal(-320)
        assert run("CHANGEYA(#uc:A, 1)", facts) == Decimal(320)

    def test_average_windows(self):
        dates = [datetime.date(2025, 12, 31), datetime.date(2026, 3, 31), datetime.date(2026, 6, 30), Q3]
        facts = {("A", d): Decimal(v) for d, v in zip(dates, (10, 20, 30, 40))}
        assert run("CAVG04X(#uc:A)", facts) == Decimal(30)  # Mar, Jun, Sep
        assert run("CAVG05X(#uc:A)", facts) == Decimal(25)  # and the prior December
        assert run("CAVG02X(#uc:A)", facts) == Decimal(35)

    def test_in(self):
        assert run("IN(uc:A[P0], '0001', '0002')", {("A", Q3): "0002"}) is True

    def test_formula_fact_source_computes_intermediates(self):
        src = FormulaFactSource({"UBPRX": parse("uc:UBPRY[P0] * 2"), "UBPRY": parse("cc:RIADA[P0] + 1")})
        src.add("RIADA", Q3, Decimal(4))
        src.add("UBPRY", Q3, Decimal(999))  # a rounded published value is overridden by its formula
        ctx = EvaluationContext(src, Q3)
        src.reportDate, src.allDates, src.contexts[Q3] = Q3, {Q3}, ctx
        assert src.computed("UBPRX", Q3) == Decimal(10)

    @pytest.mark.parametrize("computed, reported, decimals, agrees", [
        (Decimal("90.476"), Decimal("90.47"), "2", True),   # truncated
        (Decimal("90.476"), Decimal("90.48"), "2", True),   # rounded
        (Decimal("90.49"), Decimal("90.47"), "2", False),
        (Decimal("99.9999999999"), Decimal("99.99"), "2", True),  # float result just under 100
        (Decimal("676.272"), Decimal("676"), "0", True),
        (Decimal("12"), Decimal("13"), "0", False),
        ("TRST301", "TRST301", None, True),
    ])
    def test_agrees_with_reported(self, computed, reported, decimals, agrees):
        assert agreesWithReported(computed, reported, decimals) is agrees
