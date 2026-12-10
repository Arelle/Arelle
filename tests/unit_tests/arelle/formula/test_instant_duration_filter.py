from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from arelle.formula import XPathContext
from arelle.ModelFormulaObject import ModelInstantDuration
from arelle.ModelInstanceObject import ModelFact
from arelle.ModelValue import qname

VAR_QNAME = qname("v2", noPrefixIsNoNamespace=True)
END = datetime(2026, 10, 1)


def _fact(isInstant: bool, instant: datetime | None = None, start: datetime | None = None, end: datetime | None = None) -> Mock:
    fact = Mock(spec=ModelFact)
    fact.isItem = True
    fact.context = SimpleNamespace(
        isInstantPeriod=isInstant,
        isStartEndPeriod=not isInstant,
        instantDatetime=instant,
        startDatetime=start,
        endDatetime=end,
    )
    return fact


class _XPathContext:
    flattenSequence = XPathContext.XPathContext.flattenSequence
    modelItem = XPathContext.XPathContext.modelItem

    def __init__(self, inScopeVars: dict[Any, Any]) -> None:
        self.inScopeVars = inScopeVars


def _filter(otherValue: Any, facts: set[Any], cmplmt: bool) -> set[Any]:
    filterObj = SimpleNamespace(variable=VAR_QNAME, boundary="end")
    xpCtx = _XPathContext({VAR_QNAME: otherValue})
    return ModelInstantDuration.filter(filterObj, xpCtx, None, facts, cmplmt)  # type: ignore[arg-type]


class TestInstantDurationFilter:
    def test_matches_end_of_duration_fact(self) -> None:
        matching = _fact(True, instant=END)
        other = _fact(True, instant=datetime(2025, 10, 1))
        durationFact = _fact(False, start=datetime(2025, 10, 1), end=END)
        assert _filter(durationFact, {matching, other}, cmplmt=False) == {matching}
        assert _filter(durationFact, {matching, other}, cmplmt=True) == {other}

    def test_fallback_selecting_duration_fact_is_flattened(self) -> None:
        matching = _fact(True, instant=END)
        durationFact = _fact(False, start=datetime(2025, 10, 1), end=END)
        # a fallback binding holds the whole XPath result stack
        assert _filter([[durationFact]], {matching}, cmplmt=False) == {matching}

    @pytest.mark.parametrize(
        "otherValue",
        [
            pytest.param([0], id="fallback-sequence"),
            pytest.param(0, id="fallback-atomic"),
            pytest.param([[0]], id="fallback-result-stack"),
            pytest.param(None, id="unbound"),
            pytest.param([_fact(False, end=END), _fact(False, end=END)], id="multiple-facts"),
        ],
    )
    @pytest.mark.parametrize("cmplmt", [False, True])
    def test_non_fact_variable_raises_type_error(self, otherValue: Any, cmplmt: bool) -> None:
        with pytest.raises(XPathContext.XPathException) as excinfo:
            _filter(otherValue, {_fact(True, instant=END)}, cmplmt=cmplmt)
        assert excinfo.value.code == "err:XPTY0004"

    def test_non_fact_variable_without_candidates_does_not_raise(self) -> None:
        assert _filter([0], set(), cmplmt=False) == set()

    def test_non_fact_variable_with_only_duration_candidates_does_not_raise(self) -> None:
        # xfi:is-instant-period(.) is false for duration candidates, so `and` short-circuits
        facts = {_fact(False, start=datetime(2025, 10, 1), end=END)}
        assert _filter([0], facts, cmplmt=False) == set()
        assert _filter([0], facts, cmplmt=True) == facts

    @pytest.mark.parametrize("otherValue", [_fact(True, instant=END), [_fact(True, instant=END)]], ids=["fact", "sequence"])
    def test_instant_fact_variable_matches_no_facts(self, otherValue: Any) -> None:
        facts = {_fact(True, instant=END)}
        assert _filter(otherValue, facts, cmplmt=False) == set()
        assert _filter(otherValue, facts, cmplmt=True) == facts
