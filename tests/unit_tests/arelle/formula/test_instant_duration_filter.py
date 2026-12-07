from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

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


def _filter(otherValue: Any, facts: set[Any], cmplmt: bool) -> set[Any]:
    filterObj = SimpleNamespace(variable=VAR_QNAME, boundary="end")
    xpCtx = SimpleNamespace(inScopeVars={VAR_QNAME: otherValue})
    return ModelInstantDuration.filter(filterObj, xpCtx, None, facts, cmplmt)  # type: ignore[arg-type]


class TestInstantDurationFilter:
    def test_matches_end_of_duration_fact(self) -> None:
        matching = _fact(True, instant=END)
        other = _fact(True, instant=datetime(2025, 10, 1))
        durationFact = _fact(False, start=datetime(2025, 10, 1), end=END)
        assert _filter(durationFact, {matching, other}, cmplmt=False) == {matching}
        assert _filter(durationFact, {matching, other}, cmplmt=True) == {other}

    @pytest.mark.parametrize(
        "otherValue",
        [
            pytest.param([0], id="fallback-sequence"),
            pytest.param(0, id="fallback-atomic"),
            pytest.param(None, id="unbound"),
            pytest.param(_fact(True, instant=END), id="instant-fact"),
        ],
    )
    def test_non_duration_variable_matches_no_facts(self, otherValue: Any) -> None:
        facts = {_fact(True, instant=END)}
        assert _filter(otherValue, facts, cmplmt=False) == set()
        assert _filter(otherValue, facts, cmplmt=True) == facts
