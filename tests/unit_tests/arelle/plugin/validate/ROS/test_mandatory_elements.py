from __future__ import annotations

from datetime import date
from types import SimpleNamespace
from typing import Any

import pytest

from arelle.ModelValue import qname
from arelle.XbrlConst import qnIXbrl11Hidden
from arelle.XmlValidateConst import INVALID, VALID
from arelle.plugin.validate.ROS.PluginValidationDataExtension import (
    CURRENT_AND_PRIOR_PERIOD_ELEMENTS,
    MANDATORY_ELEMENTS,
    PluginValidationDataExtension,
    ReportingPeriod,
)

NS = {
    "bus": "http://www.xbrl.org/uk/bus",
    "ie-dpl": "http://www.revenue.ie/dpl",
    "core": "http://www.xbrl.org/uk/core",
    "ie-common": "http://www.xbrl.org/ie/common",
}
START, END = date(2024, 1, 1), date(2024, 12, 31)
PRIOR_START, PRIOR_END = date(2023, 1, 1), date(2023, 12, 31)


def _duration(start: date, end: date, dims: bool = False) -> Any:
    return SimpleNamespace(
        qnameDims={"d": "m"} if dims else {},
        isInstantPeriod=False,
        isStartEndPeriod=True,
        startDatetime=SimpleNamespace(date=lambda: start),
        endDate=end,
        instantDate=None,
    )


def _instant(d: date, dims: bool = False) -> Any:
    return SimpleNamespace(
        qnameDims={"d": "m"} if dims else {},
        isInstantPeriod=True,
        isStartEndPeriod=False,
        startDatetime=None,
        endDate=d,
        instantDate=d,
    )


def _fact(context: Any, value: Any = 1, hidden: bool = False, valid: int = VALID, nil: bool = False) -> Any:
    return SimpleNamespace(
        context=context,
        xValue=value,
        isNil=nil,
        xValid=valid,
        ancestorQnames={qnIXbrl11Hidden} if hidden else set(),
    )


def _check(facts: dict[Any, list[Any]], hasCRO: bool = True, nsMap: dict[str, str] | None = None) -> Any:
    modelXbrl = SimpleNamespace(factsByQname=facts)
    return PluginValidationDataExtension("ROS").checkMandatoryElements(modelXbrl, NS if nsMap is None else nsMap, hasCRO)  # type: ignore[arg-type]


def _q(prefix: str, local: str) -> Any:
    return qname(NS[prefix], f"{prefix}:{local}")


def _valid_facts() -> dict[Any, list[Any]]:
    facts: dict[Any, list[Any]] = {
        _q("bus", "StartDateForPeriodCoveredByReport"): [_fact(_duration(START, END), START)],
        _q("bus", "EndDateForPeriodCoveredByReport"): [_fact(_instant(END), END)],
        _q("bus", "EntityCurrentLegalOrRegisteredName"): [_fact(_instant(END), "Acme")],
        _q("ie-common", "CompaniesRegistrationOfficeNumber"): [_fact(_instant(END), "123456", hidden=True)],
    }
    for prefix, local in MANDATORY_ELEMENTS[CURRENT_AND_PRIOR_PERIOD_ELEMENTS]:
        ctxs = [_instant(END), _instant(PRIOR_END)] if local == "Equity" else [_duration(START, END), _duration(PRIOR_START, PRIOR_END)]
        facts[_q(prefix, local)] = [_fact(c) for c in ctxs]
    return facts


def _missing(facts: dict[Any, list[Any]], hasCRO: bool = True) -> set[tuple[str, str | None]]:
    result = _check(facts, hasCRO)
    return {(q.localName, p) for q, p in result.missing}


def test_valid_filing() -> None:
    result = _check(_valid_facts())
    assert result.missing == []
    assert result.conflictingDates == []


def test_prior_period_missing() -> None:
    facts = _valid_facts()
    facts[_q("ie-dpl", "DPLTurnoverRevenue")] = facts[_q("ie-dpl", "DPLTurnoverRevenue")][:1]
    assert _missing(facts) == {("DPLTurnoverRevenue", ReportingPeriod(PRIOR_START, PRIOR_END).label("prior"))}


def test_zero_value_accepted_but_nil_rejected() -> None:
    facts = _valid_facts()
    facts[_q("core", "Equity")] = [_fact(_instant(END), 0), _fact(_instant(PRIOR_END), 0)]
    assert _missing(facts) == set()
    facts[_q("core", "Equity")] = [_fact(_instant(END), None, nil=True), _fact(_instant(PRIOR_END), 0)]
    assert _missing(facts) == {("Equity", ReportingPeriod(START, END).label("current"))}


@pytest.mark.parametrize("local", ["DPLTurnoverRevenue", "EntityCurrentLegalOrRegisteredName"])
def test_hidden_and_invalid_and_dimensioned_rejected(local: str) -> None:
    prefix = "bus" if local.startswith("Entity") else "ie-dpl"
    ctx = _instant(END) if prefix == "bus" else _duration(START, END)
    for bad in (_fact(ctx, hidden=True), _fact(ctx, valid=INVALID), _fact(_instant(END, dims=True) if prefix == "bus" else _duration(START, END, dims=True))):
        facts = _valid_facts()
        facts[_q(prefix, local)] = [bad]
        assert (local, ReportingPeriod(START, END).label("current")) in _missing(facts)


def test_period_mismatch() -> None:
    facts = _valid_facts()
    facts[_q("ie-dpl", "DPLGrossProfitLoss")] = [_fact(_duration(START, date(2024, 6, 30))), _fact(_duration(PRIOR_START, PRIOR_END))]
    facts[_q("core", "Equity")] = [_fact(_instant(date(2024, 6, 30))), _fact(_instant(PRIOR_END))]
    assert _missing(facts) == {
        ("DPLGrossProfitLoss", ReportingPeriod(START, END).label("current")),
        ("Equity", ReportingPeriod(START, END).label("current")),
    }


def test_hidden_allowed_for_start_date_and_cro() -> None:
    facts = _valid_facts()
    facts[_q("bus", "StartDateForPeriodCoveredByReport")] = [_fact(_duration(START, END), START, hidden=True)]
    assert _missing(facts) == set()
    facts[_q("bus", "StartDateForPeriodCoveredByReport")] = [_fact(_duration(START, END, dims=True), START)]
    assert _missing(facts) == {("StartDateForPeriodCoveredByReport", None)}


def test_cro_required_only_with_cro_scheme() -> None:
    facts = _valid_facts()
    del facts[_q("ie-common", "CompaniesRegistrationOfficeNumber")]
    assert _missing(facts, hasCRO=False) == set()
    assert _missing(facts, hasCRO=True) == {("CompaniesRegistrationOfficeNumber", None)}


@pytest.mark.parametrize("bad", ["hidden", "duration", "mismatch"])
def test_end_date_must_be_unhidden_instant_matching_its_value(bad: str) -> None:
    facts = _valid_facts()
    end = _q("bus", "EndDateForPeriodCoveredByReport")
    facts[end] = {
        "hidden": [_fact(_instant(END), END, hidden=True)],
        "duration": [_fact(_duration(START, END), END)],
        "mismatch": [_fact(_instant(END), date(2024, 12, 30))],
    }[bad]
    # period unavailable, so only the end date is reported (name check needs a period)
    assert _missing(facts) == {("EndDateForPeriodCoveredByReport", None)}


def test_missing_start_date_skips_period_checks() -> None:
    facts = _valid_facts()
    del facts[_q("bus", "StartDateForPeriodCoveredByReport")]
    del facts[_q("ie-dpl", "DPLTurnoverRevenue")]
    assert _missing(facts) == {("StartDateForPeriodCoveredByReport", None)}


def test_conflicting_dates_skip_period_checks_but_not_cro() -> None:
    facts = _valid_facts()
    facts[_q("bus", "StartDateForPeriodCoveredByReport")].append(_fact(_duration(START, END), date(2024, 2, 1)))
    facts[_q("bus", "EndDateForPeriodCoveredByReport")].append(_fact(_instant(date(2024, 11, 30)), date(2024, 11, 30)))
    del facts[_q("ie-dpl", "DPLTurnoverRevenue")]
    del facts[_q("ie-common", "CompaniesRegistrationOfficeNumber")]
    result = _check(facts)
    assert {q.localName for q, _ in result.conflictingDates} == {"StartDateForPeriodCoveredByReport", "EndDateForPeriodCoveredByReport"}
    assert {(q.localName, p) for q, p in result.missing} == {("CompaniesRegistrationOfficeNumber", None)}


def test_conflicting_dates_report_the_conflicting_values() -> None:
    facts = _valid_facts()
    facts[_q("bus", "StartDateForPeriodCoveredByReport")].append(_fact(_duration(START, END), date(2024, 2, 1)))
    result = _check(facts)
    assert [(q.localName, d) for q, d in result.conflictingDates] == [("StartDateForPeriodCoveredByReport", [START, date(2024, 2, 1)])]


def test_ineligible_start_date_is_ignored_alongside_a_valid_one() -> None:
    facts = _valid_facts()
    start = _q("bus", "StartDateForPeriodCoveredByReport")
    facts[start].append(_fact(_duration(START, END, dims=True), date(2024, 2, 1)))
    facts[start].append(_fact(_duration(START, END), date(2024, 2, 2), valid=INVALID))
    facts[start].append(_fact(_duration(START, END), None, nil=True))
    result = _check(facts)
    assert result.missing == []
    assert result.conflictingDates == []


def test_missing_namespaces_do_not_produce_errors() -> None:
    nsMap = {k: v for k, v in NS.items() if k != "ie-common"}
    facts = _valid_facts()
    del facts[_q("ie-common", "CompaniesRegistrationOfficeNumber")]
    assert _check(facts, hasCRO=True, nsMap=nsMap).missing == []


def test_leap_day_prior_period() -> None:
    assert PluginValidationDataExtension("ROS")._minusOneYear(date(2024, 2, 29)) == date(2023, 2, 28)
