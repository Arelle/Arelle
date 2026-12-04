"""
See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

from arelle.Cntlr import Cntlr
from arelle.ModelValue import QName
from arelle.ValidateXbrl import ValidateXbrl
from arelle.typing import TypeGetText
from arelle.utils.validate.ValidationPlugin import ValidationPlugin
from .PluginValidationDataExtension import PluginValidationDataExtension


_: TypeGetText

CURRENCIES_DIMENSION = "CurrenciesDimension"
EQUITY = "Equity"
IE_PROFIT_LOSS = "ProfitLossBeforeTax"
IE_PROFIT_LOSS_ORDINARY = "ProfitLossOnOrdinaryActivitiesBeforeTax"
PRINCIPAL_CURRENCY = "PrincipalCurrencyUsedInBusinessReport"
TURNOVER_REVENUE = "DPLTurnoverRevenue"

PREFIX_BUS = "bus"
PREFIX_CORE = "core"
PREFIX_COMMON = "ie-common"
PREFIX_DPL = "ie-dpl"


class ValidationPluginExtension(ValidationPlugin):
    def newPluginData(self, cntlr: Cntlr, validateXbrl: ValidateXbrl | None) -> PluginValidationDataExtension:
        assert validateXbrl is not None

        # valid, unhidden, undimensionalized fact for both the current and prior reporting period
        currentAndPriorPeriodMandatoryElements = frozenset(
            QName.fromParts(localName, validateXbrl.modelXbrl.prefixedNamespaces[prefix], prefix) for prefix, localName in [
                (PREFIX_DPL, TURNOVER_REVENUE),
                (PREFIX_DPL, "DPLGovernmentGrantIncome"),
                (PREFIX_DPL, "DPLOtherOperatingIncome"),
                (PREFIX_DPL, "DPLGrossProfitLoss"),
                (PREFIX_DPL, "DPLStaffCostsEmployeeBenefitsExpense"),
                (PREFIX_DPL, "DPLSubcontractorCosts"),
                (PREFIX_DPL, "DPLProfitLossBeforeTax"),
                (PREFIX_CORE, EQUITY)
            ] if prefix in validateXbrl.modelXbrl.prefixedNamespaces
        )

        # valid, unhidden, undimensionalized fact for the current reporting period only
        currentPeriodMandatoryElements = frozenset(
            QName.fromParts(localName, validateXbrl.modelXbrl.prefixedNamespaces[prefix], prefix) for prefix, localName in [
                (PREFIX_BUS, "EntityCurrentLegalOrRegisteredName")
            ] if prefix in validateXbrl.modelXbrl.prefixedNamespaces
        )

        # valid, undimensionalized fact must exist; may be hidden, no period check.
        croNumberElement = QName.fromParts(
            "CompaniesRegistrationOfficeNumber", validateXbrl.modelXbrl.prefixedNamespaces[PREFIX_COMMON], PREFIX_COMMON
        ) if PREFIX_COMMON in validateXbrl.modelXbrl.prefixedNamespaces else None

        # valid, undimensionalized fact must exist; start may be hidden, end can not be hidden
        startDateElement = QName.fromParts(
            "StartDateForPeriodCoveredByReport", validateXbrl.modelXbrl.prefixedNamespaces[PREFIX_BUS], PREFIX_BUS
        ) if PREFIX_BUS in validateXbrl.modelXbrl.prefixedNamespaces else None
        endDateElement = QName.fromParts(
            "EndDateForPeriodCoveredByReport", validateXbrl.modelXbrl.prefixedNamespaces[PREFIX_BUS], PREFIX_BUS
        ) if PREFIX_BUS in validateXbrl.modelXbrl.prefixedNamespaces else None

        return PluginValidationDataExtension(
            self.name,
            currentAndPriorPeriodMandatoryQns=currentAndPriorPeriodMandatoryElements,
            currentPeriodMandatoryQns=currentPeriodMandatoryElements,
            croNumberQn=croNumberElement,
            startDateQn=startDateElement,
            endDateQn=endDateElement
        )
