"""
See COPYRIGHT.md for copyright information.
"""

from __future__ import annotations
import regex as re
from collections.abc import Mapping
from dataclasses import field
from datetime import date, datetime
from typing import Any
from arelle.ModelValue import QName, qname
from arelle.XbrlConst import qnIXbrl11Hidden
from arelle.XmlValidateConst import VALID
from arelle.ModelDocumentType import ModelDocumentType
from dataclasses import dataclass
from arelle.ModelXbrl import ModelXbrl
from arelle.utils.PluginData import PluginData

TAXONOMY_REFERENCES = [
    "https://xbrl.frc.org.uk/ireland/FRS-101/2019-01-01/ie-FRS-101-2019-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/FRS-101/2022-01-01/ie-FRS-101-2022-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/FRS-101/2023-01-01/ie-FRS-101-2023-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/FRS-101/2025-01-01/ie-FRS-101-2025-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/FRS-101/2026-01-01/ie-FRS-101-2026-01-01.xsd",

    "https://xbrl.frc.org.uk/ireland/FRS-102/2019-01-01/ie-FRS-102-2019-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/FRS-102/2022-01-01/ie-FRS-102-2022-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/FRS-102/2023-01-01/ie-FRS-102-2023-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/FRS-102/2025-01-01/ie-FRS-102-2025-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/FRS-102/2026-01-01/ie-FRS-102-2026-01-01.xsd",

    "https://xbrl.frc.org.uk/ireland/IFRS/2019-01-01/ie-IFRS-2019-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/IFRS/2022-01-01/ie-IFRS-2022-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/IFRS/2023-01-01/ie-IFRS-2023-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/IFRS/2025-01-01/ie-IFRS-2025-01-01.xsd",
    "https://xbrl.frc.org.uk/ireland/IFRS/2026-01-01/ie-IFRS-2026-01-01.xsd",

    "https://raw.githubusercontent.com/revenue-ie/dpl/master/schemas/ct/combined/2017-09-01/IE-FRS-101-IE-DPL-2017-09-01.xsd",
    "https://raw.githubusercontent.com/revenue-ie/dpl/master/schemas/ct/combined/2017-09-01/IE-FRS-102-IE-DPL-2017-09-01.xsd",
    "https://raw.githubusercontent.com/revenue-ie/dpl/master/schemas/ct/combined/2017-09-01/IE-EU-IFRS-IE-DPL-2017-09-01.xsd",
]

SCHEMA_PATTERNS = {
    "http://www.revenue.ie/": re.compile(r"^(\d{7}[A-Z]{1,2}|CHY\d{1,5})$"),
    "http://www.cro.ie/": re.compile(r"^\d{1,6}$")
}

UK_REF_NS_PATTERN = re.compile(r"^http://xbrl.frc.org.uk/general/\d{4,}-\d{2,}-\d{2,}/ref$")

TR_NAMESPACES = {
    "http://www.xbrl.org/inlineXBRL/transformation/2010-04-20",
    "http://www.xbrl.org/inlineXBRL/transformation/2011-07-31",
    "http://www.xbrl.org/inlineXBRL/transformation/2015-02-26"
}


CURRENT_AND_PRIOR_PERIOD_ELEMENTS = "CURRENT_AND_PRIOR_PERIOD_ELEMENTS"
CURRENT_PERIOD_ELEMENTS = "CURRENT_PERIOD_ELEMENTS"
START_DATE_ELEMENT = "START_DATE_ELEMENT"
END_DATE_ELEMENT = "END_DATE_ELEMENT"
CRO_NUMBER_ELEMENT = "CRO_NUMBER_ELEMENT"

MANDATORY_ELEMENTS = {
    # valid, unhidden, undimensionalized fact for both the current and prior reporting period
    CURRENT_AND_PRIOR_PERIOD_ELEMENTS: [
        ("ie-dpl", "DPLTurnoverRevenue"),
        ("ie-dpl", "DPLGovernmentGrantIncome"),
        ("ie-dpl", "DPLOtherOperatingIncome"),
        ("ie-dpl", "DPLGrossProfitLoss"),
        ("ie-dpl", "DPLStaffCostsEmployeeBenefitsExpense"),
        ("ie-dpl", "DPLSubcontractorCosts"),
        ("ie-dpl", "DPLProfitLossBeforeTax"),
        ("core", "Equity")
    ],

    # valid, unhidden, undimensionalized fact for the current reporting period only
    CURRENT_PERIOD_ELEMENTS: [
        ("bus", "EntityCurrentLegalOrRegisteredName")
    ],

    # valid, undimensionalized fact must exist; may be hidden, no period check.
    CRO_NUMBER_ELEMENT: ("ie-common", "CompaniesRegistrationOfficeNumber"),

    # valid, undimensionalized fact must exist; start may be hidden, end can not be hidden
    START_DATE_ELEMENT: ("bus", "StartDateForPeriodCoveredByReport"),
    END_DATE_ELEMENT: ("bus", "EndDateForPeriodCoveredByReport"),
}


@dataclass(frozen=True)
class ReportingPeriod:
    start: date
    end: date

    def label(self, name: str) -> str:
        return f"{name} period {self.start.isoformat()} to {self.end.isoformat()}"


@dataclass
class MandatoryElementResult:
    # (element, period description or None when the requirement has no period)
    missing: list[tuple[QName, str | None]] = field(default_factory=list)
    # (element, conflicting values)
    conflictingDates: list[tuple[QName, list[date]]] = field(default_factory=list)


@dataclass
class PluginValidationDataExtension(PluginData):
    _filingTypes: set[str] | None = None
    _unexpectedTaxonomyReferences: set[str] | None = None
    _numIxDocs: int | None = None

    def filingTypeInformation(self, modelXbrl: ModelXbrl) -> None:
        filingTypes = set()
        unexpectedTaxonomyReferences = set()
        numIxDocs = 0
        for doc in modelXbrl.urlDocs.values():
            if doc.type == ModelDocumentType.INLINEXBRL:
                numIxDocs += 1
                for referencedDoc in doc.referencesDocument.keys():
                    if referencedDoc.type == ModelDocumentType.SCHEMA:
                        if referencedDoc.uri in TAXONOMY_REFERENCES:
                            filingTypes.add(referencedDoc.uri)
                        else:
                            unexpectedTaxonomyReferences.add(referencedDoc.uri)

        self._filingTypes = filingTypes
        self._unexpectedTaxonomyReferences = unexpectedTaxonomyReferences
        self._numIxDocs = numIxDocs

    def getFilingTypes(self, modelXbrl: ModelXbrl) -> set[str]:
        if self._filingTypes is None:
            self.filingTypeInformation(modelXbrl)
        return self._filingTypes

    def getNumIxDocs(self, modelXbrl: ModelXbrl) -> int:
        if self._numIxDocs is None:
            self.filingTypeInformation(modelXbrl)
        return self._numIxDocs

    def getUnexpectedTaxonomyReferences(self, modelXbrl: ModelXbrl) -> set[str]:
        if self._unexpectedTaxonomyReferences is None:
            self.filingTypeInformation(modelXbrl)
        return self._unexpectedTaxonomyReferences

    def checkMandatoryElements(
            self,
            modelXbrl: ModelXbrl,
            nsMap: Mapping[str, str],
            hasCRO: bool,
    ) -> MandatoryElementResult:
        mandatory = {}
        for mandatoryType, elements in MANDATORY_ELEMENTS.items():
            if isinstance(elements, list):
                mandatory[mandatoryType] = []
                for element in elements:
                    if element[0] in nsMap:
                        ns = nsMap[element[0]]
                        mandatory[mandatoryType].append(qname(ns, element[0] + ":" + element[1]))
            if isinstance(elements, tuple):
                if elements[0] in nsMap:
                    ns = nsMap[elements[0]]
                    mandatory[mandatoryType] = qname(ns, elements[0] + ":" + elements[1])

        result = MandatoryElementResult()

        mandatoryCRONumberElement = mandatory.get(CRO_NUMBER_ELEMENT)
        if hasCRO and mandatoryCRONumberElement is not None and not any(self._isEligibleFact(f, requireUnhidden=False) for f in self._facts(modelXbrl, mandatoryCRONumberElement)):
            result.missing.append((mandatoryCRONumberElement, None))

        currentPeriod, priorPeriod = self._getReportingPeriods(modelXbrl, mandatory, result)

        if currentPeriod is None or priorPeriod is None:
            return result

        required: list[tuple[qname, list[tuple[str, ReportingPeriod]]]] = []
        for concept in mandatory.get(CURRENT_AND_PRIOR_PERIOD_ELEMENTS, []):
            required.append((concept, [("current", currentPeriod), ("prior", priorPeriod)]))
        for concept in mandatory.get(CURRENT_PERIOD_ELEMENTS, []):
            required.append((concept, [("current", currentPeriod)]))
        for concept, periods in required:
            eligible = [f for f in self._facts(modelXbrl, concept) if self._isEligibleFact(f, requireUnhidden=True)]
            for periodName, period in periods:
                if not any(self._factMatchesPeriod(f, period) for f in eligible):
                    result.missing.append((concept, period.label(periodName)))
        return result

    def _getReportingPeriods(
            self,
            modelXbrl: ModelXbrl,
            mandatoryElements: dict[str, list[QName] | QName],
            result: MandatoryElementResult,
    ) -> tuple[ReportingPeriod | None, ReportingPeriod | None]:
        startDates: set[date] = set()
        endDates: set[date] = set()

        startDateElement = mandatoryElements.get(START_DATE_ELEMENT)
        eligibleStarts = [
            d for f in self._facts(modelXbrl, startDateElement)
            if self._isEligibleFact(f, requireUnhidden=False)
               and (d := self._dateValue(f)) is not None
        ]
        if not eligibleStarts and startDateElement is not None:
            result.missing.append((startDateElement, None))
        startDates.update(eligibleStarts)

        endDateElement = mandatoryElements.get(END_DATE_ELEMENT)
        eligibleEnds = [
            d for f in self._facts(modelXbrl, endDateElement)
            if self._isEligibleFact(f, requireUnhidden=True)
               and (d := self._dateValue(f)) is not None
               and f.context.isInstantPeriod
               and f.context.instantDate == d
        ]
        if not eligibleEnds and endDateElement is not None:
            result.missing.append((endDateElement, None))
        endDates.update(eligibleEnds)

        conflict = False
        if len(startDates) > 1:
            conflict = True
            result.conflictingDates.append((startDateElement, sorted(startDates)))
        if len(endDates) > 1:
            conflict = True
            result.conflictingDates.append((endDateElement, sorted(endDates)))

        if conflict or len(startDates) != 1 or len(endDates) != 1:
            return None, None

        startDate = next(iter(startDates))
        endDate = next(iter(endDates))
        return (
            ReportingPeriod(startDate, endDate),
            ReportingPeriod(self._minusOneYear(startDate), self._minusOneYear(endDate))
        )

    def _isEligibleFact(self, fact: Any, requireUnhidden: bool) -> bool:
        """Fact is valid, non-nil (zero is fine), undimensioned and, if required, not hidden."""
        context = fact.context
        return (
                fact is not None
                and context is not None
                and not context.qnameDims
                and not fact.isNil
                and fact.xValid >= VALID
                and not (requireUnhidden and qnIXbrl11Hidden in fact.ancestorQnames)
        )

    def _factMatchesPeriod(self, fact: Any, period: ReportingPeriod) -> bool:
        context = fact.context
        if context.isInstantPeriod:
            return bool(context.instantDate == period.end)
        if context.isStartEndPeriod:
            start = context.startDatetime
            return start is not None and start.date() == period.start and context.endDate == period.end
        return False

    def _minusOneYear(self, d: date) -> date:
        try:
            return d.replace(year=d.year - 1)
        except ValueError:  # 29 Feb
            return d.replace(year=d.year - 1, day=28)

    def _dateValue(self, fact: Any) -> date | None:
        value = fact.xValue
        if isinstance(value, datetime):
            return value.date()
        if isinstance(value, date):
            return value
        return None

    def _facts(self, modelXbrl: ModelXbrl, qname: QName) -> list[Any]:
        if qname is None:
            return []
        return [f for f in modelXbrl.factsByQname.get(qname, []) if f is not None]  # type: ignore[arg-type]
