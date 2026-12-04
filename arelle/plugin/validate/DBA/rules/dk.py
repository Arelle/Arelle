"""
See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from arelle.ModelInstanceObject import ModelFact
from arelle.XbrlConst import ixbrlAll
from arelle.typing import TypeGetText
from arelle.ValidateXbrl import ValidateXbrl
from arelle.utils.PluginHooks import ValidationHook
from arelle.utils.validate.Decorator import validation
from arelle.utils.validate.Validation import Validation
from ..DisclosureSystems import ARL_DISCLOSURE_SYSTEMS
from ..PluginValidationDataExtension import PluginValidationDataExtension

_: TypeGetText


def _isInIxHidden(fact: ModelFact) -> bool:
    """True when a fact is nested inside an Inline XBRL hidden element."""
    parent = fact.getparent()
    while parent is not None:
        if parent.localName == "hidden" and parent.namespaceURI in ixbrlAll:
            return True
        parent = parent.getparent()
    return False


def _conceptName(fact: ModelFact) -> str:
    qname = fact.qname
    if qname is None:
        return ""
    if qname.prefix:
        return f"{qname.prefix}:{qname.localName}"
    return qname.localName


def _isAllowedHiddenFact(
        fact: ModelFact,
        pluginData: PluginValidationDataExtension,
) -> bool:
    qname = fact.qname
    if qname in pluginData.allowedHiddenConceptQns:
        return True
    context = fact.context
    if context is None or qname not in {
        pluginData.reportingPeriodStartDateQn,
        pluginData.reportingPeriodEndDateQn,
    }:
        return False
    member = context.qnameDims.get(pluginData.typeOfReportingPeriodDimensionQn)
    return (
        member is not None
        and member.memberQname == pluginData.registeredReportingPeriodDeviatingFromReportedReportingPeriodDueArbitraryDatesMemberQn
    )


@validation(
    hook=ValidationHook.XBRL_FINALLY,
    disclosureSystems=ARL_DISCLOSURE_SYSTEMS,
)
def rule_dk_unallowed_hidden_fact(
        pluginData: PluginValidationDataExtension,
        val: ValidateXbrl,
        *args: Any,
        **kwargs: Any,
) -> Iterable[Validation]:
    """
    DK:unallowedHiddenFact: Only concepts on the Erhvervsstyrelsen hidden-element
    accept list may be hidden. gsd:ReportingPeriodStartDate and
    gsd:ReportingPeriodEndDate are allowed only with member
    RegisteredReportingPeriodDeviatingFromReportedReportingPeriodDueArbitraryDatesMember.
    """
    unallowedFacts = [
        fact
        for fact in val.modelXbrl.facts
        if _isInIxHidden(fact) and not _isAllowedHiddenFact(fact, pluginData)
    ]
    if not unallowedFacts:
        return
    concepts = ", ".join(sorted({_conceptName(fact) for fact in unallowedFacts}))
    yield Validation.warning(
        codes="DK:unallowedHiddenFact",
        msg=_("The following concepts are not allowed to be hidden: %(concepts)s."),
        modelObject=unallowedFacts,
        concepts=concepts,
    )
