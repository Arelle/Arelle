"""
See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations
from collections import defaultdict, OrderedDict
from math import (log10, isnan, isinf, fabs, floor, pow)
from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN, ROUND_HALF_UP, ROUND_DOWN
from typing import TYPE_CHECKING, Iterable, TypeAlias
from regex import compile as re_compile
import hashlib
from arelle import Locale, XbrlConst, XbrlUtil
from arelle.ModelDtsObject import ModelRelationship, ModelConcept
from arelle.ModelObject import ObjectPropertyViewWrapper
from arelle.ModelValue import TypeXValue
from arelle.PythonUtil import flattenSequence, strTruncate
from arelle.typing import TypeGetText
from arelle.XmlValidateConst import VALID
from arelle.utils.Contexts import partitionModelXbrlContexts
from arelle.utils.Units import partitionModelXbrlUnits
from arelle.utils.validate.Validation import Validation

if TYPE_CHECKING:
    from decimal import _DecimalNew
    from arelle.ModelInstanceObject import ModelFact, ModelUnit, ModelContext
    from arelle.ModelXbrl import ModelXbrl
    from arelle.ModelObject import ModelObject
else:
    ModelFact = None # circular import with ModelInstanceObject

_: TypeGetText


def init() -> None: # prevent circular imports
    global ModelFact
    if ModelFact is None:
        from arelle.ModelInstanceObject import ModelFact

class ValidateCalcsMode:
    NONE = 0                        # no calculations linkbase validation
    XBRL_v2_1_INFER_PRECISION = 1   # pre-2010 spec v2.1 mode
    XBRL_v2_1 = 2                   # post-2010 spec v2.1 mode
    XBRL_v2_1_DEDUPLICATE = 3       # post-2010 spec v2.1 with deduplication
    ROUND_TO_NEAREST = 4            # calculations 1.1 round-to-nearest mode
    TRUNCATION = 5                  # calculations 1.1 truncation mode

    @staticmethod
    def label(enum: int) -> str | None: # must be dynamic using language choice when selecting enum choice
        if enum == ValidateCalcsMode.NONE:
            return  _("No calculations linkbase checks")
        if enum == ValidateCalcsMode.XBRL_v2_1_INFER_PRECISION:
            return  _("Pre-2010 XBRL 2.1 calculations validation inferring precision")
        if enum == ValidateCalcsMode.XBRL_v2_1:
            return   _("XBRL 2.1 calculations linkbase checks")
        if enum == ValidateCalcsMode.XBRL_v2_1_DEDUPLICATE:
            return  _("XBRL v2.1 calculations linkbase with de-duplication")
        if enum == ValidateCalcsMode.ROUND_TO_NEAREST:
            return  _("Calculations 1.1 round-to-nearest mode")
        if enum == ValidateCalcsMode.TRUNCATION:
            return  _("Calculations 1.1 truncation mode")
        return None

    @staticmethod
    def menu() -> OrderedDict[str, int]: # must be dynamic class method to map to current language choice
        return OrderedDict((
            (_("No calculation checks"), ValidateCalcsMode.NONE),
            # omit pre-2010 spec v2.1 mode, XBRL_v2_1_INFER_PRECISION
            (_("Calc 1.0 calculations"), ValidateCalcsMode.XBRL_v2_1),
            (_("Calc 1.0 with de-duplication"), ValidateCalcsMode.XBRL_v2_1_DEDUPLICATE),
            (_("Calc 1.1 round-to-nearest mode"), ValidateCalcsMode.ROUND_TO_NEAREST),
            (_("Calc 1.1 truncation mode"), ValidateCalcsMode.TRUNCATION)
        ))


oimXbrlxeBlockingErrorCodes = {
        "xbrlxe:nonDimensionalSegmentScenarioContent",
        "xbrlxe:nonStandardFootnoteResourceRole",
        "xbrlxe:unsupportedTuple",
        "xbrlxe:unexpectedContextContent",
        "xbrlxe:unlinkedFootnoteResource",
        "xbrlxe:unsupportedComplexTypedDimension",
        "xbrlxe:unsupportedExternalRoleRef",
        "xbrlxe:unsupportedFraction",
        "xbrlxe:unsupportedLinkbaseReference",
        "xbrlxe:unsupportedXmlBase",
        "xbrlxe:unsupportedZeroPrecisionFact"
        }
numberPattern = re_compile("[-+]?[0]*([1-9]?[0-9]*)([.])?(0*)([1-9]?[0-9]*)?([eE])?([-+]?[0-9]*)?")
ZERO = Decimal(0)
ONE = Decimal(1)
TWO = Decimal(2)
TEN = Decimal(10)
NaN = Decimal("NaN")
floatNaN = float("NaN")
floatINF = float("INF")
INCONSISTENT = "*inconsistent*" # singleton
NIL_FACT_SET = "*nilFactSet*" # singleton
# RANGE values are (lower, upper, incl Lower bound, incl upper bound)
ZERO_RANGE = (0,0,True,True)
EMPTY_SET: set[str] = set()


def rangeToStr(a: Decimal | str, b: Decimal | str, inclA: bool, inclB: bool) -> str:
    return {True:"[", False: "("}[inclA] + f"{a}, {b}" + {True:"]", False: ")"}[inclB]


def validate(modelXbrl: ModelXbrl, validateCalcs: int) -> Iterable[Validation]:
    yield from ValidateXbrlCalcs(modelXbrl, validateCalcs).validate()


FactsType: TypeAlias = defaultdict[tuple[ModelConcept, "ModelObject", int, "ModelUnit"], list[ModelFact]]
ConceptType: TypeAlias = defaultdict[ModelConcept, set[tuple["ModelObject", int, "ModelUnit"]]]


class ValidateXbrlCalcs:
    def __init__(self, modelXbrl: ModelXbrl, validateCalcs: int) -> None:
        self.modelXbrl = modelXbrl
        self.inferDecimals = validateCalcs != ValidateCalcsMode.XBRL_v2_1_INFER_PRECISION
        self.deDuplicate = validateCalcs == ValidateCalcsMode.XBRL_v2_1_DEDUPLICATE
        self.xbrl21 = validateCalcs in (ValidateCalcsMode.XBRL_v2_1_INFER_PRECISION, ValidateCalcsMode.XBRL_v2_1, ValidateCalcsMode.XBRL_v2_1_DEDUPLICATE)
        self.calc11 = validateCalcs in (ValidateCalcsMode.ROUND_TO_NEAREST, ValidateCalcsMode.TRUNCATION)
        self.calc11t = validateCalcs == ValidateCalcsMode.TRUNCATION
        self.calc11suffix = "Truncation" if self.calc11t else "Rounding"
        self.mapContext: dict[ModelContext, ModelContext] = {}
        self.mapUnit: dict[ModelUnit, ModelUnit] = {}
        self.sumFacts: FactsType = defaultdict(list)
        self.sumConceptBindKeys: ConceptType = defaultdict(set)
        self.itemFacts: FactsType = defaultdict(list)
        self.itemConceptBindKeys: ConceptType = defaultdict(set)
        self.duplicateKeyFacts: dict[tuple[ModelConcept, ModelObject, int, ModelUnit], ModelFact] = {}
        self.duplicatedFacts: set[ModelFact] = set()
        self.calc11KeyFacts: FactsType = defaultdict(list)
        self.consistentDupFacts: set[ModelFact] = set()
        self.esAlFacts: defaultdict[tuple[ModelConcept, ModelObject, int], list[ModelFact]] = defaultdict(list)
        self.esAlConceptBindKeys: defaultdict[ModelConcept, set[tuple[ModelObject, int]]] = defaultdict(set)
        self.conceptsInEssencesAlias: set[ModelConcept] = set()
        self.requiresElementFacts: defaultdict[ModelConcept, list[ModelFact]] = defaultdict(list)
        self.conceptsInRequiresElement: set[ModelConcept] = set()

    def validate(self) -> Iterable[Validation]:
        # note that calc linkbase checks need to be performed even if no facts in instance (e.g., to detect duplicate relationships)
        modelXbrl = self.modelXbrl
        xbrl21 = self.xbrl21
        calc11 = self.calc11 # round or truncate
        calc11t = self.calc11t # truncate
        sumConceptItemRels: defaultdict[ModelObject, dict[ModelObject, ModelRelationship]] = defaultdict(dict) # for calc11 dup sum-item detection

        if xbrl21:
            if not self.modelXbrl.contexts and not self.modelXbrl.facts:
                return # skip if no contexts or facts (note that in calc11 mode the dup relationships test is nonetheless required)
            if not self.inferDecimals: # infering precision is now contrary to XBRL REC section 5.2.5.2
                modelXbrl.info("xbrl.5.2.5.2:inferringPrecision","Validating calculations inferring precision.")
        elif calc11:
            oimErrs = set()
            for i in range(len(modelXbrl.errors) - 1, -1, -1):
                e = modelXbrl.errors[i]
                if isinstance(e, str) and e in oimXbrlxeBlockingErrorCodes:
                    del modelXbrl.errors[i] # remove the oim errors from modelXbrl.errors
                    oimErrs.add(e)
            if "xbrlxe:unsupportedTuple" in oimErrs:
                # ignore this error and change to warning
                yield Validation.warning(
                    "calc11e:tuplesInReportWarning",
                    _("Validating of calculations ignores tuples."),
                )
            if oimErrs - {"xbrlxe:unsupportedTuple"}:
                yield Validation.warning(
                    "calc11e:oimIncompatibleReportWarning",
                    _("Validating of calculations is skipped due to OIM errors."),
                )
                return

        # identify equal contexts
        modelXbrl.profileActivity()
        for exemplar_context, *contexts in partitionModelXbrlContexts(modelXbrl).values():
            for context in contexts:
                self.mapContext[context] = exemplar_context
        modelXbrl.profileActivity("... identify equal contexts", minTimeToShow=1.0)

        # identify equal units
        for exemplar_unit, *units in partitionModelXbrlUnits(modelXbrl).values():
            for unit in units:
                self.mapUnit[unit] = exemplar_unit
        modelXbrl.profileActivity("... identify equal units", minTimeToShow=1.0)

        # identify concepts participating in essence-alias relationships
        # identify calcluation & essence-alias base sets (by key)
        if xbrl21:
            for baseSetKey in modelXbrl.baseSets.keys():
                arcrole, ELR, linkqname, arcqname = baseSetKey
                if (
                    not ELR or
                    not linkqname or
                    not arcqname or
                    arcrole not in (XbrlConst.essenceAlias, XbrlConst.requiresElement)
                ):
                    continue
                conceptsSet = {XbrlConst.essenceAlias:self.conceptsInEssencesAlias,
                               XbrlConst.requiresElement:self.conceptsInRequiresElement}[arcrole]
                for modelRel in modelXbrl.relationshipSet(arcrole,ELR,linkqname,arcqname).modelRelationships:
                    for concept in (modelRel.fromModelObject, modelRel.toModelObject):
                        if concept is not None and concept.qname is not None:
                            conceptsSet.add(concept)  # type: ignore[arg-type]
            modelXbrl.profileActivity("... identify requires-element and esseance-aliased concepts", minTimeToShow=1.0)

        assert modelXbrl.modelDocument is not  None, "modelXbrl.modelDocument is None"
        self.bindFacts(modelXbrl.facts, [modelXbrl.modelDocument.xmlRootElement])
        modelXbrl.profileActivity("... bind facts", minTimeToShow=1.0)

        allArcroles = flattenSequence(
            ({XbrlConst.summationItem, XbrlConst.essenceAlias, XbrlConst.requiresElement} if xbrl21 else EMPTY_SET) |
            ({XbrlConst.summationItem, XbrlConst.summationItem11} if calc11 else EMPTY_SET))
        summationArcroles = flattenSequence(
            ({XbrlConst.summationItem} if xbrl21 else EMPTY_SET) |
            ({XbrlConst.summationItem, XbrlConst.summationItem11} if calc11 else EMPTY_SET))

        # identify calcluation & essence-alias base sets (by key)
        for baseSetKey in modelXbrl.baseSets.keys():
            arcrole, ELR, linkqname, arcqname = baseSetKey
            if (
                not ELR or
                not linkqname or
                not arcqname or
                arcrole not in allArcroles
            ):
                continue
            relsSet = modelXbrl.relationshipSet(arcrole,ELR,linkqname,arcqname)
            sumConceptItemRels.clear()
            if arcrole in summationArcroles:
                fromRelationships = relsSet.fromModelObjects()
                for sumConcept, modelRels in fromRelationships.items():
                    sumBindingKeys = self.sumConceptBindKeys[sumConcept]  # type: ignore[index]
                    dupBindingKeys = set()
                    boundSumKeys: set[tuple[ModelObject, int, ModelUnit]] = set()
                    # determine boundSums
                    for modelRel in modelRels:
                        itemConcept = modelRel.toModelObject
                        if itemConcept is not None and itemConcept.qname is not None:
                            itemBindingKeys = self.itemConceptBindKeys[itemConcept]  # type: ignore[index]
                            boundSumKeys |= sumBindingKeys & itemBindingKeys
                            if calc11:
                                siRels = sumConceptItemRels[sumConcept]
                                if itemConcept in siRels:
                                    yield Validation.error("calc11e:duplicateCalculationRelationships",
                                        _("Duplicate summation-item relationships from total concept %(sumConcept)s to contributing concept %(itemConcept)s in link role %(linkrole)s"),
                                        modelObject=(siRels[itemConcept], modelRel), linkrole=modelRel.linkrole,
                                        sumConcept=sumConcept.qname, itemConcept=itemConcept.qname)
                                siRels[itemConcept] = modelRel
                                if not sumConcept.isDecimal or not itemConcept.isDecimal:  # type: ignore[attr-defined]
                                    yield Validation.error("calc11e:nonDecimalItemNode",
                                        _("The source and target of a Calculations v1.1 relationship MUST both be decimal concepts: %(sumConcept)s, %(itemConcept)s, link role %(linkrole)s"),
                                        modelObject=(sumConcept, itemConcept, modelRel), linkrole=modelRel.linkrole,
                                        sumConcept=sumConcept.qname, itemConcept=itemConcept.qname)

                    # add up rounded items
                    boundSums: defaultdict[tuple[ModelObject, int, ModelUnit], Decimal] = defaultdict(Decimal) # sum of facts meeting factKey
                    boundIntervals: dict[tuple[ModelObject, int, ModelObject], tuple[Decimal, Decimal, bool, bool]] = {} # interval sum of facts meeting factKey
                    blockedIntervals = set() # bind Keys for summations which have an inconsistency
                    boundSummationItems = defaultdict(list) # corresponding fact refs for messages
                    boundIntervalItems = defaultdict(list) # corresponding fact refs for messages
                    for modelRel in modelRels:
                        w = modelRel.weightDecimal
                        itemConcept = modelRel.toModelObject
                        if itemConcept is None:
                            continue
                        for itemBindKey in boundSumKeys:
                            ancestor, contextHash, unit = itemBindKey
                            factKey = (itemConcept, ancestor, contextHash, unit)
                            _itemFacts = self.itemFacts.get(factKey, ())  # type: ignore[arg-type]
                            if xbrl21:
                                for fact in _itemFacts:
                                    if not fact.isNil:
                                        if fact in self.duplicatedFacts:
                                            dupBindingKeys.add(itemBindKey)
                                        elif fact not in self.consistentDupFacts:
                                            roundedValue = roundFact(fact, self.inferDecimals)
                                            boundSums[itemBindKey] += roundedValue * w  # type: ignore[operator]
                                            boundSummationItems[itemBindKey].append(wrappedFactWithWeight(fact,w,roundedValue))  # type: ignore[arg-type]
                            if calc11 and _itemFacts:
                                validation, (y1, y2, iY1, iY2) = self.consistentFactValueInterval(_itemFacts, calc11t)
                                if validation is not None:
                                    yield validation
                                if y1 is INCONSISTENT:
                                    blockedIntervals.add(itemBindKey)
                                elif y1 is not NIL_FACT_SET:
                                    x1, x2, iX1, iX2 = boundIntervals.get(itemBindKey, ZERO_RANGE)
                                    y1 *= w  # type: ignore[operator]
                                    y2 *= w  # type: ignore[operator]
                                    if y2 < y1:  # type: ignore[operator]
                                        y1, y2 = y2, y1
                                    boundIntervals[itemBindKey] = (x1 + y1, x2 + y2, iX1 and iY1, iX2 and iY2)  # type: ignore[operator,assignment]
                                    boundIntervalItems[itemBindKey].extend(_itemFacts)
                    for sumBindKey in boundSumKeys:
                        ancestor, contextHash, unit = sumBindKey
                        factKey = (sumConcept, ancestor, contextHash, unit)
                        if factKey not in self.sumFacts:
                            continue
                        sumFacts = self.sumFacts[factKey]  # type: ignore[index]
                        if xbrl21:
                            for fact in sumFacts:
                                if fact.isNil:
                                    continue
                                if fact in self.duplicatedFacts:
                                    dupBindingKeys.add(sumBindKey)
                                elif (sumBindKey in boundSums and sumBindKey not in dupBindingKeys
                                      and fact not in self.consistentDupFacts
                                      and not (len(sumFacts) > 1 and not self.deDuplicate)): # don't bind if sum duplicated without dedup option
                                    roundedSum = roundFact(fact, self.inferDecimals)
                                    roundedItemsSum = roundFact(fact, self.inferDecimals, vDecimal=boundSums[sumBindKey])
                                    if roundedItemsSum != roundFact(fact, self.inferDecimals):
                                        d = inferredDecimals(fact)
                                        if isnan(d) or isinf(d):
                                            d = 4
                                        _boundSummationItems = boundSummationItems[sumBindKey]
                                        unreportedContribingItemQnames = [] # list the missing/unreported contributors in relationship order
                                        for modelRel in modelRels:
                                            itemConcept = modelRel.toModelObject
                                            if (itemConcept is not None and
                                                (itemConcept, ancestor, contextHash, unit) not in self.itemFacts):
                                                unreportedContribingItemQnames.append(str(itemConcept.qname))
                                        yield Validation.inconsistency("xbrl.5.2.5.2:calcInconsistency",
                                            _("Calculation inconsistent from %(concept)s in link role %(linkrole)s reported sum %(reportedSum)s computed sum %(computedSum)s context %(contextID)s unit %(unitID)s unreportedContributingItems %(unreportedContributors)s"),
                                            modelObject=wrappedSummationAndItems(fact, roundedSum, _boundSummationItems),
                                            concept=sumConcept.qname, linkrole=ELR,
                                            linkroleDefinition=modelXbrl.roleTypeDefinition(ELR),
                                            reportedSum=Locale.format_decimal(modelXbrl.locale, roundedSum, 1, max(d,0)),  # type: ignore[arg-type]
                                            computedSum=Locale.format_decimal(modelXbrl.locale, roundedItemsSum, 1, max(d,0)),  # type: ignore[arg-type]
                                            contextID=fact.context.id, unitID=fact.unit.id if fact.unit is not None else "(none)",  # type: ignore[union-attr]
                                            unreportedContributors=", ".join(unreportedContribingItemQnames) or "none")
                                        del unreportedContribingItemQnames[:]
                        if calc11:
                            validation, (s1, s2, incls1, incls2) = self.consistentFactValueInterval(sumFacts, calc11t)
                            if validation is not None:
                                yield validation
                            if s1 is not INCONSISTENT and s1 is not NIL_FACT_SET and sumBindKey not in blockedIntervals and sumBindKey in boundIntervals:
                                x1, x2, inclx1, inclx2 = boundIntervals[sumBindKey]
                                a = max(s1, x1)  # type: ignore[type-var]
                                b = min(s2, x2)  # type: ignore[type-var]
                                inclA = incls1 | inclx1
                                inclB = incls2 | inclx2
                                if (a == b and not (inclA and inclB)) or (a > b):  # type: ignore[operator]
                                    yield Validation.inconsistency("calc11e:inconsistentCalculationUsing" + self.calc11suffix,
                                        _("Calculation inconsistent from %(concept)s in link role %(linkrole)s reported sum %(reportedSum)s computed sum %(computedSum)s context %(contextID)s unit %(unitID)s"),
                                        modelObject=sumFacts + boundIntervalItems[sumBindKey],
                                        concept=sumConcept.qname, linkrole=ELR,
                                        linkroleDefinition=modelXbrl.roleTypeDefinition(ELR),
                                        reportedSum=rangeToStr(s1,s2,incls1,incls2),  # type: ignore[arg-type]
                                        computedSum=rangeToStr(x1,x2,inclx1,inclx2),
                                        contextID=sumFacts[0].context.id, unitID=sumFacts[0].unit.id if sumFacts[0].unit is not None else "(none)")  # type: ignore[union-attr]
                    boundSummationItems.clear() # dereference facts in list
                    boundIntervalItems.clear()
            elif arcrole == XbrlConst.essenceAlias:
                for modelRel in relsSet.modelRelationships:
                    essenceConcept = modelRel.fromModelObject
                    aliasConcept = modelRel.toModelObject
                    essenceBindingKeys = self.esAlConceptBindKeys[essenceConcept]  # type: ignore[index]
                    aliasBindingKeys = self.esAlConceptBindKeys[aliasConcept]  # type: ignore[index]
                    for esAlBindKey in essenceBindingKeys & aliasBindingKeys:
                        ancestor, contextHash = esAlBindKey
                        essenceFactsKey = (essenceConcept, ancestor, contextHash)
                        aliasFactsKey = (aliasConcept, ancestor, contextHash)
                        if essenceFactsKey in self.esAlFacts and aliasFactsKey in self.esAlFacts:
                            for eF in self.esAlFacts[essenceFactsKey]:  # type: ignore[index]
                                for aF in self.esAlFacts[aliasFactsKey]:  # type: ignore[index]
                                    essenceUnit = self.mapUnit.get(eF.unit,eF.unit)  # type: ignore[arg-type]
                                    aliasUnit = self.mapUnit.get(aF.unit,aF.unit)  # type: ignore[arg-type]
                                    if essenceUnit != aliasUnit:
                                        yield Validation.inconsistency("xbrl.5.2.6.2.2:essenceAliasUnitsInconsistency",
                                            _("Essence-Alias inconsistent units from %(essenceConcept)s to %(aliasConcept)s in link role %(linkrole)s context %(contextID)s"),
                                            modelObject=(modelRel, eF, aF),
                                            essenceConcept=essenceConcept.qname, aliasConcept=aliasConcept.qname,  # type: ignore[union-attr]
                                            linkrole=ELR,
                                            linkroleDefinition=modelXbrl.roleTypeDefinition(ELR),
                                            contextID=eF.context.id)  # type: ignore[union-attr]
                                    if not XbrlUtil.vEqual(eF, aF):
                                        yield Validation.inconsistency("xbrl.5.2.6.2.2:essenceAliasUnitsInconsistency",
                                            _("Essence-Alias inconsistent value from %(essenceConcept)s to %(aliasConcept)s in link role %(linkrole)s context %(contextID)s"),
                                            modelObject=(modelRel, eF, aF),
                                            essenceConcept=essenceConcept.qname, aliasConcept=aliasConcept.qname,  # type: ignore[union-attr]
                                            linkrole=ELR,
                                            linkroleDefinition=modelXbrl.roleTypeDefinition(ELR),
                                            contextID=eF.context.id)  # type: ignore[union-attr]
            elif arcrole == XbrlConst.requiresElement:
                for modelRel in relsSet.modelRelationships:
                    sourceConcept = modelRel.fromModelObject
                    requiredConcept = modelRel.toModelObject
                    if sourceConcept in self.requiresElementFacts and \
                       not requiredConcept in self.requiresElementFacts:
                            yield Validation.inconsistency("xbrl.5.2.6.2.4:requiresElementInconsistency",
                                _("Requires-Element %(requiringConcept)s missing required fact for %(requiredConcept)s in link role %(linkrole)s"),
                                modelObject=sourceConcept,
                                requiringConcept=sourceConcept.qname, requiredConcept=requiredConcept.qname,  # type: ignore[union-attr]
                                linkrole=ELR,
                                linkroleDefinition=modelXbrl.roleTypeDefinition(ELR))
        modelXbrl.profileActivity("... find inconsistencies", minTimeToShow=1.0)
        modelXbrl.profileActivity() # reset

    def bindFacts(self, facts: Iterable[ModelFact], ancestors: list[ModelObject]) -> None:
        for f in facts:
            concept = f.concept
            if concept is not None and f.xValid >= VALID:
                # index facts by their calc relationship set
                if concept.isNumeric:
                    for ancestor in ancestors:
                        # tbd: uniqify context and unit
                        context = self.mapContext.get(f.context,f.context)  # type: ignore[arg-type]
                        # must use nonDimAwareHash to achieve s-equal comparison of contexts
                        contextHash = context.contextNonDimAwareHash if context is not None else hash(None)
                        unit = self.mapUnit.get(f.unit,f.unit)  # type: ignore[arg-type]
                        calcKey = (concept, ancestor, contextHash, unit)
                        self.itemFacts[calcKey].append(f)  # type: ignore[index]
                        bindKey: tuple[ModelObject, int, ModelUnit] = (ancestor, contextHash, unit)  # type: ignore[assignment]
                        self.itemConceptBindKeys[concept].add(bindKey)
                    self.sumFacts[calcKey].append(f)  # type: ignore[index] # sum only for immediate parent
                    self.sumConceptBindKeys[concept].add(bindKey)
                    # calcKey is the last ancestor added (immediate parent of fact)
                    if self.xbrl21 and not f.isNil:
                        fDup = self.duplicateKeyFacts.setdefault(calcKey, f)  # type: ignore[arg-type]
                        if fDup is not f:
                            if self.deDuplicate: # add lesser precision fact to consistentDupFacts
                                if self.inferDecimals:
                                    d = inferredDecimals(f); dDup = inferredDecimals(fDup)
                                    dMin = min((d, dDup)); pMin = None
                                    hasAccuracy = (not isnan(d) and not isnan(dDup))
                                    fIsMorePrecise = (d > dDup)
                                else:
                                    p = inferredPrecision(f); pDup = inferredPrecision(fDup)
                                    dMin = None; pMin = min((p, pDup))
                                    hasAccuracy = (p != 0)
                                    fIsMorePrecise = (p > pDup)
                                if (hasAccuracy and
                                    roundValue(f.value,precision=pMin,decimals=dMin) ==
                                    roundValue(fDup.value,precision=pMin,decimals=dMin)):
                                    # consistent duplicate, f more precise than fDup, replace fDup with f
                                    if fIsMorePrecise: # works for inf and integer mixtures
                                        self.duplicateKeyFacts[calcKey] = f  # type: ignore[index]
                                        self.consistentDupFacts.add(fDup)
                                    else: # fDup is more precise or equally precise
                                        self.consistentDupFacts.add(f)
                                else: # invalid accuracy or inconsistent duplicates
                                    self.duplicatedFacts.add(f)
                                    self.duplicatedFacts.add(fDup)
                            else: # add both this fact and matching calcKey'ed fact to duplicatedFacts
                                self.duplicatedFacts.add(f)
                                self.duplicatedFacts.add(fDup)
                    if self.calc11:
                        self.calc11KeyFacts[calcKey].append(f)  # type: ignore[index]
                elif concept.isTuple and not f.isNil and not self.calc11:
                    self.bindFacts(f.modelTupleFacts, ancestors + [f])

                # index facts by their essence alias relationship set
                if concept in self.conceptsInEssencesAlias and not f.isNil:
                    ancestor = ancestors[-1]    # only care about direct parent
                    context = self.mapContext.get(f.context,f.context)  # type: ignore[arg-type]
                    contextHash = context.contextNonDimAwareHash if context is not None else hash(None)
                    esAlKey = (concept, ancestor, contextHash)
                    self.esAlFacts[esAlKey].append(f)
                    esAlBindKey = (ancestor, contextHash)
                    self.esAlConceptBindKeys[concept].add(esAlBindKey)
                # index facts by their requires element usage
                if concept in self.conceptsInRequiresElement:
                    self.requiresElementFacts[concept].append(f)

    def consistentFactValueInterval(
            self,
            fList: list[ModelFact],
            truncate: bool = False
        ) -> tuple[
        Validation | None,
        tuple[str | Decimal | None, str | Decimal | None, bool, bool]
    ]:
        _excessDigitFacts = []
        if any(f.isNil for f in fList):
            if all(f.isNil for f in fList):
                return None, (NIL_FACT_SET,NIL_FACT_SET,True,True)
            _inConsistent = True # provide error message
        else: # not all have same decimals
            a = b = None
            inclA = inclB = _inConsistent = False
            decVals: dict[float | int, TypeXValue] = {}
            for f in fList:
                _v = f.xValue
                if isnan(_v):  # type: ignore[arg-type]
                    if len(fList) > 1:
                        _inConsistent = True
                    break
                _d = inferredDecimals(f)
                if insignificantDigits(_v, decimals=_d):  # type: ignore[arg-type]
                    _excessDigitFacts.append(f)
                elif _d in decVals:
                    _inConsistent |= _v != decVals[_d]
                else:
                    decVals[_d] = _v
                    _a, _b, _inclA, _inclB = rangeValue(_v, _d, truncate=truncate)  # type: ignore[arg-type]
                    if a is None or _a >= a:
                        a = _a
                        inclA |= _inclA
                    if b is None or _b <= b:
                        b = _b
                        inclB |= _inclB
            _inConsistent |= (a == b and not(inclA and inclB)) or (a > b)  # type: ignore[operator]
        if _excessDigitFacts:
            return Validation.inconsistency("calc11e:excessDigits",
                _("Calculations check stopped for excess digits in fact values %(element)s: %(values)s, %(contextIDs)s."),
                modelObject=fList, element=_excessDigitFacts[0].qname,
                contextIDs=", ".join(sorted(set(f.contextID for f in _excessDigitFacts))),  # type: ignore[misc]
                values=", ".join(strTruncate(f.value,64) for f in _excessDigitFacts)
            ), (INCONSISTENT, INCONSISTENT,True,True)
        if _inConsistent:
            return Validation.inconsistency(
                "calc11e:disallowedDuplicateFactsUsingTruncation" if self.calc11t else "oime:disallowedDuplicateFacts",
                _("Calculations check stopped for duplicate fact values %(element)s: %(values)s, %(contextIDs)s."),
                modelObject=fList, element=fList[0].qname,
                contextIDs=", ".join(sorted(set(f.contextID for f in fList))),  # type: ignore[misc]
                values=", ".join(strTruncate(f.value,64) for f in fList)
            ), (INCONSISTENT, INCONSISTENT,True,True)
        return None, (a, b, inclA, inclB)

def roundFact(fact: ModelFact, inferDecimals: bool = False, vDecimal: Decimal | None = None) -> Decimal:
    if vDecimal is None:
        vStr = fact.value
        try:
            vDecimal = Decimal(vStr)
            vFloatFact = float(vStr)
        except (InvalidOperation, ValueError): # would have been a schema error reported earlier
            vDecimal = NaN
            vFloatFact = floatNaN
    else: #only vFloat is defined, may not need vStr unless inferring precision from decimals
        if vDecimal.is_nan():
            return vDecimal
        vStr = None
        try:
            vFloatFact = float(fact.value)
        except ValueError:
            vFloatFact = floatNaN
    dStr = fact.decimals
    pStr = fact.precision
    if dStr == "INF" or pStr == "INF":
        vRounded = vDecimal
    elif inferDecimals: #infer decimals, round per 4.6.7.2, e.g., half-down
        if pStr:
            p = int(pStr)
            if p == 0:
                vRounded = NaN
            elif vDecimal == 0:
                vRounded = ZERO
            else:
                vAbs = fabs(vFloatFact)
                d = p - int(floor(log10(vAbs))) - 1
                # defeat binary rounding to nearest even
                #if trunc(fmod(vFloat * (10 ** d),2)) != 0:
                #    vFloat += 10 ** (-d - 1) * (1.0 if vFloat > 0 else -1.0)
                #vRounded = round(vFloat, d)
                vRounded = decimalRound(vDecimal, d, ROUND_HALF_EVEN)
        elif dStr:
            d = int(dStr)
            # defeat binary rounding to nearest even
            #if trunc(fmod(vFloat * (10 ** d),2)) != 0:
            #    vFloat += 10 ** (-d - 1) * (-1.0 if vFloat > 0 else 1.0)
            #vRounded = round(vFloat, d)
            #vRounded = round(vFloat,d)
            vRounded = decimalRound(vDecimal, d, ROUND_HALF_EVEN)
        else: # no information available to do rounding (other errors xbrl.4.6.3 error)
            vRounded = vDecimal
    else: # infer precision
        if dStr:
            match = numberPattern.match(vStr if vStr else str(vDecimal))
            if match:
                nonZeroInt, period, zeroDec, nonZeroDec, e, exp = match.groups()
                p = (len(nonZeroInt) if nonZeroInt and (len(nonZeroInt)) > 0 else -len(zeroDec)) + \
                    (int(exp) if exp and (len(exp) > 0) else 0) + \
                    (int(dStr))
            else:
                p = 0
        elif pStr:
            p = int(pStr)
        else: # no rounding information
            p = None
        if p == 0:
            vRounded = NaN
        elif vDecimal == 0:
            vRounded = vDecimal
        elif p is not None:  # round per 4.6.7.1, half-up
            vAbs = vDecimal.copy_abs()  # type: ignore[assignment]
            log = vAbs.log10()  # type: ignore[attr-defined]
            # defeat rounding to nearest even
            d = p - int(log) - (1 if vAbs >= 1 else 0)
            vRounded = decimalRound(vDecimal, d, ROUND_HALF_UP)
        else: # no information available to do rounding (other errors xbrl.4.6.3 error)
            vRounded = vDecimal
    return vRounded

def decimalRound(x: Decimal, d: int | float, rounding: str) -> Decimal:
    if x.is_normal() and -28 <= d <= 28: # prevent exception with excessive quantization digits
        if d >= 0:
            return x.quantize(ONE.scaleb(int(-d)),rounding)
        else: # quantize only seems to work on fractional part, convert integer to fraction at scaled point
            return x.scaleb(d).quantize(ONE,rounding) * (TEN ** Decimal(-d))  # type: ignore[arg-type] # multiply by power of 10 to prevent scaleb scientific notatino
    return x # infinite, NaN, zero, or excessive decimal digits ( > 28 )

def inferredPrecision(fact: ModelFact) -> float | int:
    vStr = fact.value
    dStr = fact.decimals
    pStr = fact.precision
    if dStr == "INF" or pStr == "INF":
        return floatINF
    try:
        vFloat = float(vStr)
        if dStr:
            match = numberPattern.match(vStr if vStr else str(vFloat))
            if match:
                nonZeroInt, period, zeroDec, nonZeroDec, e, exp = match.groups()
                p = (len(nonZeroInt) if nonZeroInt else (-len(zeroDec) if nonZeroDec else 0)) + \
                    (int(exp) if exp else 0) + \
                    (int(dStr))
                if p < 0:
                    p = 0 # "pathological case" 2.1 spec example 13 line 7
            else:
                p = 0
        else:
            return int(pStr)  # type: ignore[arg-type]
    except ValueError:
        return floatNaN
    if p == 0:
        return 0
    elif vFloat == 0:
        return 0
    else:
        return p

def inferredDecimals(fact: ModelFact) -> float | int:
    vStr = fact.value
    dStr = fact.decimals
    pStr = fact.precision
    if dStr == "INF" or pStr == "INF":
        return floatINF
    try:
        if pStr:
            p = int(pStr)
            if p == 0:
                return floatNaN # =0 cannot be determined
            vFloat = float(vStr)
            if vFloat == 0:
                return floatINF # =0 cannot be determined
            else:
                vAbs = fabs(vFloat)
                return p - int(floor(log10(vAbs))) - 1
        elif dStr:
            return int(dStr)
    except ValueError:
        pass
    return floatNaN

def roundValue(value: str | Decimal, precision: int | float | str | None = None, decimals: int | float | str | None = None, scale: str | None = None) -> Decimal:
    try:
        vDecimal = Decimal(value)
        if scale:
            iScale = int(scale)
            vDecimal = vDecimal.scaleb(iScale)
        if precision is not None:
            vFloat = float(value)
            if scale:
                vFloat = pow(vFloat, iScale)
    except (InvalidOperation, ValueError, TypeError): # would have been a schema error reported earlier  None gives Type Error (e.g., xsi:nil)
        return NaN
    if precision is not None:
        if not isinstance(precision, (int,float)):
            if precision == "INF":
                precision = floatINF
            else:
                try:
                    precision = int(precision)
                except ValueError: # would be a schema error
                    precision = floatNaN
        if isinf(precision):
            vRounded = vDecimal
        elif precision == 0 or isnan(precision):
            vRounded = NaN
        elif vFloat == 0:
            vRounded = ZERO
        else:
            vAbs = fabs(vFloat)
            log = log10(vAbs)
            d = precision - int(log) - (1 if vAbs >= 1 else 0)
            vRounded = decimalRound(vDecimal, d, ROUND_HALF_UP)
    elif decimals is not None:
        if not isinstance(decimals, (int,float)):
            if decimals == "INF":
                decimals = floatINF
            else:
                try:
                    decimals = int(decimals)
                except ValueError: # would be a schema error
                    decimals = floatNaN
        if isinf(decimals):
            vRounded = vDecimal
        elif isnan(decimals):
            vRounded = NaN
        else:
            vRounded = decimalRound(vDecimal, decimals, ROUND_HALF_EVEN)
    else:
        vRounded = vDecimal
    return vRounded

def rangeValue(value: _DecimalNew | ModelFact | list[ModelFact], decimals: int | float | str | None = None, truncate: bool = False) -> tuple[Decimal, Decimal, bool, bool]:
    if isinstance(value, list):
        if len(value) == 1 and isinstance(value[0], ModelFact):
            return rangeValue(value[0].xValue, inferredDecimals(value[0]), truncate=truncate)  # type: ignore[arg-type]
        # return intersection of fact value ranges
    if isinstance(value, ModelFact):
        return rangeValue(value.xValue, inferredDecimals(value), truncate=truncate)  # type: ignore[arg-type]
    try:
        vDecimal = Decimal(value)  # type: ignore[arg-type]
    except (InvalidOperation, ValueError): # would have been a schema error reported earlier
        return (NaN, NaN, True, True)
    if decimals is not None and decimals != "INF":
        if not isinstance(decimals, (int,float)):
            try:
                decimals = int(decimals)
            except ValueError: # would be a schema error
                decimals = floatNaN
        if not (isinf(decimals) or isnan(decimals)):
            dd = (TEN ** (Decimal(decimals).quantize(ONE, ROUND_DOWN) * -ONE))
            if not truncate:
                dd /= TWO
                return (vDecimal - dd, vDecimal + dd, True, True)
            elif vDecimal > 0:
                return (vDecimal, vDecimal + dd, True, False)
            elif vDecimal < 0:
                return (vDecimal - dd, vDecimal, False, True)
            else:
                return (vDecimal - dd, vDecimal + dd, False, False)
    return (vDecimal, vDecimal, True, True)


def insignificantDigits(
        value: _DecimalNew,
        decimals: int | float | Decimal | str
    ) -> tuple[Decimal, Decimal] | None:
    # Normalize value
    try:
        valueDecimal = Decimal(value)
    except (InvalidOperation, ValueError):  # would have been a schema error reported earlier
        return None
    if not valueDecimal.is_normal():  # prevent exception with excessive quantization digits
        return None
    # Normalize decimals
    if isinstance(decimals, str):
        if decimals == "INF":
            return None
        else:
            try:
                decimals = int(decimals)
            except ValueError:  # would have been a schema error reported earlier
                return None
    if isinf(decimals) or isnan(decimals) or decimals <= -28:  # prevent exception with excessive quantization digits
        return None
    if decimals > 0:
        divisor = ONE.scaleb(-decimals)  # type: ignore[arg-type] # fractional scaling doesn't produce scientific notation
    else:  # extra quantize step to prevent scientific notation for decimal number
        divisor = ONE.scaleb(-decimals).quantize(ONE, ROUND_HALF_UP)  # type: ignore[arg-type] # should never round
    try:
        quotient, insignificant = divmod(valueDecimal, divisor)
    except InvalidOperation:
        return None
    if insignificant:
        significant = quotient * divisor
        return significant, abs(insignificant)
    return None


def wrappedFactWithWeight(fact: ModelFact, weight: Decimal, roundedValue: Decimal) -> ObjectPropertyViewWrapper:
    return ObjectPropertyViewWrapper(fact, ( ("weight", weight), ("roundedValue", roundedValue)) )

def wrappedSummationAndItems(fact: ModelFact, roundedSum: Decimal, boundSummationItems: list[ObjectPropertyViewWrapper]) -> list[ObjectPropertyViewWrapper]:
    # need hash of facts and their values from boundSummationItems
    """ ARELLE-281, replace: faster python-based hash (replace with hashlib for fewer collisions)
    itemValuesHash = hash( tuple(( hash(b.modelObject.qname), hash(b.extraProperties[1][1]) )
                                 # sort by qname so we don't care about reordering of summation terms
                                 for b in sorted(boundSummationItems,
                                                       key=lambda b: b.modelObject.qname)) )
    sumValueHash = hash( (hash(fact.qname), hash(roundedSum)) )
    """
    sha256 = hashlib.sha256()
    # items hash: sort by qname so we don't care about reordering of summation terms in linkbase updates
    for b in sorted(boundSummationItems, key=lambda b: b.modelObject.qname):
        sha256.update(b.modelObject.qname.namespaceURI.encode("utf-8","replace"))  # type: ignore[union-attr] #qname of erroneous submission may not be utf-8 perfectly encodable
        sha256.update(b.modelObject.qname.localName.encode("utf-8","replace"))
        sha256.update(str(b.extraProperties[1][1]).encode("utf-8","replace"))
    itemValuesHash = sha256.hexdigest()
    # summation value hash
    sha256 = hashlib.sha256()
    sha256.update(fact.qname.namespaceURI.encode("utf-8","replace"))  # type: ignore[union-attr]
    sha256.update(fact.qname.localName.encode("utf-8","replace"))
    sha256.update(str(roundedSum).encode("utf-8","replace"))
    sumValueHash = sha256.hexdigest()
    # return list of bound summation followed by bound contributing items
    return [ObjectPropertyViewWrapper(fact,
                                      ( ("sumValueHash", sumValueHash),
                                        ("itemValuesHash", itemValuesHash),
                                        ("roundedSum", roundedSum) ))] + \
            boundSummationItems
