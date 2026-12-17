"""
See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

import datetime
import itertools
import logging
import time
from collections import defaultdict
from collections.abc import Generator, Iterable
from decimal import Decimal
from math import fabs, isinf, isnan, log10
from typing import TYPE_CHECKING, Any, TypeAlias, cast

import regex as re

from arelle import XbrlConst, XbrlUtil, XmlUtil
from arelle.Aspect import Aspect, aspectContextAspects, aspectModels, aspectModelAspect
from arelle.FunctionXs import xsString
from arelle.Locale import format_string
from arelle.ModelFormulaObject import (
    ModelAspectCover,
    ModelBooleanFilter,
    ModelExistenceAssertion,
    ModelFactVariable,
    ModelFilter,
    ModelFormula,
    ModelGeneralVariable,
    ModelParameter,
    ModelTuple,
    ModelValueAssertion,
    ModelVariable,
    ModelVariableSet,
)
from arelle.ModelObject import ModelObject
from arelle.ModelValue import QName
from arelle.PrototypeInstanceObject import DimValuePrototype
from arelle.formula import XPathContext
from arelle.typing import TypeGetText

if TYPE_CHECKING:
    from arelle.ModelDocument import ModelDocument
    from arelle.ModelDtsObject import ModelRelationship
    from arelle.ModelFormulaObject import ModelMessage
    from arelle.ModelDtsObject import ModelConcept
    from arelle.ModelInstanceObject import ModelContext, ModelDimensionValue, ModelFact, ModelUnit
    from arelle.ModelXbrl import ModelXbrl

    AspectKey: TypeAlias = int | QName
    UncoveredAspectFacts: TypeAlias = dict[AspectKey, ModelFact | None]
    CachedFilteredFacts: TypeAlias = dict[QName | str, Any]
    Evaluation: TypeAlias = dict[QName, Any]
    Facts: TypeAlias = set[ModelFact] | list[ModelFact]
else:
    ModelDimensionValue = None  # circular import with ModelInstanceObject
    ModelFact = None

_: TypeGetText

expressionVariablesPattern = re.compile(r"([^$]*)([$]\w[\w:.-]*)([^$]*)")
EMPTYSET: set[Any] = set()


def init() -> None:
    global ModelDimensionValue, ModelFact  # initialize objects that would cause recursive import
    if ModelDimensionValue is None:
        from arelle.ModelInstanceObject import ModelDimensionValue, ModelFact


def evaluate(
        xpCtx: XPathContext.XPathContext,
        varSet: ModelVariableSet,
        variablesInScope: bool = False,
        uncoveredAspectFacts: UncoveredAspectFacts | None = None,
    ) -> None:
    # for each dependent variable, find bindings
    if variablesInScope:
        stackedEvaluations = (xpCtx.evaluations, xpCtx.evaluationHashDicts)
    else:
        xpCtx.varBindings = {}
        uncoveredAspectFacts = {}
    xpCtx.evaluations = []  # list of evaluations
    xpCtx.evaluationHashDicts = {}  # hash indexs of evaluations
    try:
        xpCtx.variableSet = varSet
        if isinstance(varSet, ModelExistenceAssertion):
            varSet.evaluationsCount = 0
        if xpCtx.formulaOptions.timeVariableSetEvaluation:
            varSet.timeEvaluationStarted = timeEvaluationsStarted = time.time()
        varSet.evaluationNumber = 0
        initialTraceCount = xpCtx.modelXbrl.logCount.get(logging.getLevelName("INFO"), 0)
        evaluateVar(xpCtx, varSet, 0, {}, uncoveredAspectFacts)  # type: ignore[arg-type]
        if isinstance(varSet, ModelExistenceAssertion):
            prog = varSet.testProg
            if prog:
                assertionParamQnames = []  # set and then remove assertion variable quames
                for varRel in varSet.orderedVariableRelationships:
                    varQname = cast(QName, varRel.variableQname)
                    var = varRel.toModelObject
                    if isinstance(var, ModelParameter) and varQname not in xpCtx.inScopeVars:
                        assertionParamQnames.append(varQname)
                        xpCtx.inScopeVars[varQname] = xpCtx.inScopeVars.get(var.parameterQname)  # type: ignore[arg-type,assignment]
                result = xpCtx.evaluateBooleanValue(prog, contextItem=varSet.evaluationsCount)
                for varQname in assertionParamQnames:
                    xpCtx.inScopeVars.pop(varQname)
            else:
                result = varSet.evaluationsCount > 0
            msg = cast("ModelMessage | None", varSet.message(result, lang=xpCtx.formulaOptions.messageLang))
            unsatSeverity = cast(str, varSet.unsatisfiedSeverity(xpCtx, contextItem=varSet.evaluationsCount))
            if ((
                msg is None
                and not result
                and xpCtx.formulaOptions.traceUnmessagedUnsatisfiedAssertions
                and unsatSeverity in ("WARNING", "ERROR")
            )
                or (xpCtx.formulaOptions.traceSatisfiedAssertions and result)
                or (
                    (xpCtx.formulaOptions.traceUnsatisfiedAssertions or xpCtx.formulaOptions.errorUnsatisfiedAssertions)
                    and not result
                )
            ):
                xpCtx.modelXbrl.log(
                    unsatSeverity
                    if xpCtx.formulaOptions.traceUnmessagedUnsatisfiedAssertions
                    else "ERROR"
                    if (xpCtx.formulaOptions.errorUnsatisfiedAssertions and not result)
                    else "INFO",
                    "formula:assertionSatisfied" if result else "formula:assertionUnsatisfied",
                    _("%(label)s"),
                    modelObject=varSet,
                    label=varSet.logLabel(),
                    messageCodes=("formula:assertionSatisfied", "formula:assertionUnsatisfied"),
                )
            if xpCtx.formulaOptions.traceVariableSetExpressionResult:
                xpCtx.modelXbrl.info(
                    "formula:trace",
                    _("Existence Assertion %(xlinkLabel)s \nResult: %(result)s"),
                    modelObject=varSet,
                    xlinkLabel=varSet.xlinkLabel,
                    result=result,
                )
            if msg is not None:
                xpCtx.inScopeVars[XbrlConst.qnEaTestExpression] = varSet.test  # type: ignore[assignment]
                xpCtx.modelXbrl.log(
                    "INFO" if result else {"OK": "INFO", "WARNING": "WARNING", "ERROR": "ERROR"}[unsatSeverity],
                    "message:" + (varSet.id or varSet.xlinkLabel or _("unlabeled variableSet")),
                    "%(formulaMessage)s",
                    formulaMessage=msg.evaluate(xpCtx, contextItem=varSet.evaluationsCount),
                    modelObject=varSet,
                    label=varSet.logLabel(),
                    messageCodes=("message:{variableSetID|xlinkLabel}",),
                )
                xpCtx.inScopeVars.pop(XbrlConst.qnEaTestExpression)
            if result:
                varSet.countSatisfied += 1
            else:
                varSet.countNotSatisfied += 1
                if unsatSeverity == "OK":
                    varSet.countOkMessages += 1
                elif unsatSeverity == "WARNING":
                    varSet.countWarningMessages += 1
                elif unsatSeverity == "ERROR":
                    varSet.countErrorMessages += 1
        if xpCtx.formulaOptions.traceVariableSetExpressionResult and initialTraceCount == xpCtx.modelXbrl.logCount.get(
            logging.getLevelName("INFO"), 0
        ):
            xpCtx.modelXbrl.info(
                "formula:trace",
                _("Variable set %(xlinkLabel)s had no xpCtx.evaluations"),
                modelObject=varSet,
                xlinkLabel=varSet.xlinkLabel,
            )
        if xpCtx.formulaOptions.timeVariableSetEvaluation:
            xpCtx.modelXbrl.info(
                "formula:time",
                _("Variable set %(xlinkLabel)s time for %(count)s evaluations: %(time)s"),
                modelObject=varSet,
                xlinkLabel=varSet.xlinkLabel,
                count=varSet.evaluationNumber,
                time=format_string(xpCtx.modelXbrl.modelManager.locale, "%.3f", time.time() - timeEvaluationsStarted),
            )
        xpCtx.variableSet = None
    except XPathContext.XPathException as err:
        xpCtx.modelXbrl.error(
            err.code,
            _("Variable set %(label)s \nException: %(error)s"),
            modelObject=varSet,
            label=varSet.logLabel(),
            error=err.message,
        )
        xpCtx.variableSet = None
    if xpCtx.formulaOptions.traceVariableSetExpressionResult:
        xpCtx.modelXbrl.info(
            "formula:trace",
            _("Variable set %(xlinkLabel)s evaluations: %(evaluations)s x %(variables)s"),
            modelObject=varSet,
            xlinkLabel=varSet.xlinkLabel,
            evaluations=len(xpCtx.evaluations),
            variables=max(len(e) for e in xpCtx.evaluations) if xpCtx.evaluations else 0,
        )
    del xpCtx.evaluations[:]  # dereference
    xpCtx.evaluationHashDicts.clear()
    if variablesInScope:
        xpCtx.evaluations, xpCtx.evaluationHashDicts = stackedEvaluations
    else:
        for vb in xpCtx.varBindings.values():
            vb.close()  # dereference
        xpCtx.varBindings.clear()  # dereference
        uncoveredAspectFacts.clear()  # type: ignore[union-attr]  # dereference


def evaluateVar(
        xpCtx: XPathContext.XPathContext,
        varSet: ModelVariableSet,
        varIndex: int,
        cachedFilteredFacts: CachedFilteredFacts,
        uncoveredAspectFacts: UncoveredAspectFacts,
    ) -> None:
    if varIndex == len(varSet.orderedVariableRelationships):
        evaluateVariableBindings(xpCtx, varSet, uncoveredAspectFacts)
    else:
        bindVariables(xpCtx, varSet, varIndex, cachedFilteredFacts, uncoveredAspectFacts)


def evaluateVariableBindings(
        xpCtx: XPathContext.XPathContext,
        varSet: ModelVariableSet,
        uncoveredAspectFacts: UncoveredAspectFacts
    ) -> None:
    if factVarsExistAndAllHaveFallenBack(xpCtx):
        if xpCtx.formulaOptions.traceVariableSetExpressionResult:
            xpCtx.modelXbrl.info(
                "formula:trace",
                _("Variable set %(xlinkLabel)s skipped evaluation, all fact variables have fallen back"),
                modelObject=varSet,
                xlinkLabel=varSet.xlinkLabel,
            )
        return
    # record completed evaluation, for fallback blocking purposes
    fbVars = set(cast(QName, vb.qname) for vb in xpCtx.varBindings.values() if vb.isFallback)
    # HF try to use dict of vb by result qname
    thisEvaluation = dict((vbQn, vb.matchableBoundFact(fbVars)) for vbQn, vb in xpCtx.varBindings.items())
    if evaluationIsUnnecessary(thisEvaluation, xpCtx):
        if xpCtx.formulaOptions.traceVariableSetExpressionResult:
            xpCtx.modelXbrl.info(
                "formula:trace",
                _("Variable set %(xlinkLabel)s skipped non-different or fallback evaluation, duplicates another evaluation"),
                modelObject=varSet,
                xlinkLabel=varSet.xlinkLabel,
            )
        varSet.evaluationNumber += 1
        if xpCtx.formulaOptions.timeVariableSetEvaluation:
            now = time.time()
            xpCtx.modelXbrl.info(
                "formula:time",
                _("Variable set %(xlinkLabel)s skipped evaluation %(count)s: %(time)s sec"),
                modelObject=varSet,
                xlinkLabel=varSet.xlinkLabel,
                count=varSet.evaluationNumber,
                time=format_string(xpCtx.modelXbrl.modelManager.locale, "%.3f", now - varSet.timeEvaluationStarted),
            )
            varSet.timeEvaluationStarted = now
        if xpCtx.isRunTimeExceeded:
            raise XPathContext.RunTimeExceededException()
        if xpCtx.isVariableSetRunTimeExceeded:
            raise XPathContext.VariableSetRunTimeExceededException()
        xpCtx.modelXbrl.profileActivity(
            "...   evaluation {0} (skipped)".format(varSet.evaluationNumber), minTimeToShow=10.0
        )
        return
    xpCtx.modelXbrl.profileActivity("...   evaluation {0}".format(varSet.evaluationNumber), minTimeToShow=10.0)
    for vQn, vBoundFact in thisEvaluation.items():  # varQn, fact or tuple of facts bound to var
        if vQn not in xpCtx.evaluationHashDicts:
            xpCtx.evaluationHashDicts[vQn] = defaultdict(set)
        xpCtx.evaluationHashDicts[vQn][hash(vBoundFact)].add(len(xpCtx.evaluations))  # hash and eval index
    xpCtx.evaluations.append(thisEvaluation)  # complete evaluations tuple

    if not evaluateVariableSetPreconditions(xpCtx, varSet):
        if xpCtx.formulaOptions.timeVariableSetEvaluation:
            varSet.evaluationNumber += 1
            now = time.time()
            xpCtx.modelXbrl.info(
                "formula:time",
                _("Variable set %(xlinkLabel)s precondition blocked evaluation %(count)s: %(time)s sec"),
                modelObject=varSet,
                xlinkLabel=varSet.xlinkLabel,
                count=varSet.evaluationNumber,
                time=format_string(
                    xpCtx.modelXbrl.modelManager.locale, "%.3f", now - varSet.timeEvaluationStarted
                ),
            )
            varSet.timeEvaluationStarted = now
        if xpCtx.isRunTimeExceeded:
            raise XPathContext.RunTimeExceededException()
        if xpCtx.isVariableSetRunTimeExceeded:
            raise XPathContext.VariableSetRunTimeExceededException()
        return

    # evaluate variable set
    if isinstance(varSet, ModelExistenceAssertion):
        varSet.evaluationsCount += 1
    else:
        result: Any
        if isinstance(varSet, ModelTuple):
            result = "(tuple)"
            traceOf = "Tuple"
        elif isinstance(varSet, ModelFormula):
            result = xpCtx.evaluate(varSet.valueProg)  # type: ignore[arg-type]
            traceOf = "Formula"
        elif isinstance(varSet, ModelValueAssertion):
            result = xpCtx.evaluateBooleanValue(varSet.testProg)  # type: ignore[arg-type]
            msg = cast("ModelMessage | None", varSet.message(result, lang=xpCtx.formulaOptions.messageLang))
            unsatSeverity = cast(str, varSet.unsatisfiedSeverity(xpCtx))
            if msg is not None:
                xpCtx.inScopeVars[XbrlConst.qnVaTestExpression] = varSet.test  # type: ignore[assignment]
                _modelObjects: list[ModelObject] = [varSet]
                for vb in xpCtx.varBindings.values():
                    if not vb.isFallback:
                        if vb.isBindAsSequence:
                            if isinstance(vb.yieldedEvaluation, (list, tuple)):
                                _modelObjects.extend(vb.yieldedEvaluation)
                        elif vb.yieldedFact is not None:
                            _modelObjects.append(vb.yieldedFact)
                xpCtx.modelXbrl.log(
                    "INFO" if result else {"OK": "INFO", "WARNING": "WARNING", "ERROR": "ERROR"}[unsatSeverity],
                    "message:" + (varSet.id or varSet.xlinkLabel or _("unlabeled variableSet")),
                    "%(formulaMessage)s",
                    formulaMessage=msg.evaluate(xpCtx),
                    modelObject=_modelObjects,
                    label=varSet.logLabel(),
                    messageCodes=("message:{variableSetID|xlinkLabel}",),
                )
                xpCtx.inScopeVars.pop(XbrlConst.qnVaTestExpression)
            if result:
                varSet.countSatisfied += 1
            else:
                varSet.countNotSatisfied += 1
                if unsatSeverity == "OK":
                    varSet.countOkMessages += 1
                elif unsatSeverity == "WARNING":
                    varSet.countWarningMessages += 1
                elif unsatSeverity == "ERROR":
                    varSet.countErrorMessages += 1

            if ((
                msg is None
                and not result
                and xpCtx.formulaOptions.traceUnmessagedUnsatisfiedAssertions
                and unsatSeverity in ("WARNING", "ERROR")
            )
                or (xpCtx.formulaOptions.traceSatisfiedAssertions and result)
                or ((
                    xpCtx.formulaOptions.traceUnsatisfiedAssertions
                    or xpCtx.formulaOptions.errorUnsatisfiedAssertions
                ) and not result)
            ):
                _modelObjects = [varSet]
                factVarBindings = []
                for vb in sorted(xpCtx.varBindings.values(), key=lambda _vb: cast(QName, _vb.qname)):
                    if vb.isFallback:
                        factVarBindings.append(
                            ", \n${}: fallback {}".format(vb.qname, xpCtx.flattenSequence(vb.values))
                        )
                    else:
                        if vb.isBindAsSequence:
                            if isinstance(vb.yieldedEvaluation, (list, tuple)):
                                _modelObjects.extend(vb.yieldedEvaluation)
                        elif vb.yieldedFact is not None:
                            _modelObjects.append(vb.yieldedFact)
                        if vb.yieldedFact is not None:
                            if vb.yieldedFact.isItem:
                                factVarBindings.append(
                                    ", \n${}: {} context {}".format(
                                        vb.qname, vb.yieldedFact.qname, cast("ModelContext", vb.yieldedFactContext).id
                                    )
                                )
                            elif vb.yieldedFact.isTuple and isinstance(vb.yieldedFact.parentElement, ModelFact):
                                factVarBindings.append(
                                    ", \n${}: {} tuple {}".format(
                                        vb.qname, vb.yieldedFact.qname, vb.yieldedFact.parentElement.qname
                                    )
                                )
                xpCtx.modelXbrl.log(
                    unsatSeverity
                    if xpCtx.formulaOptions.traceUnmessagedUnsatisfiedAssertions
                    else "ERROR"
                    if (xpCtx.formulaOptions.errorUnsatisfiedAssertions and not result)
                    else "INFO",
                    "formula:assertionSatisfied" if result else "formula:assertionUnsatisfied",
                    _("%(label)s%(factVarBindings)s"),
                    modelObject=_modelObjects,
                    label=varSet.logLabel(),
                    factVarBindings="".join(factVarBindings) + ("\n" if factVarBindings else ""),
                    messageCodes=("formula:assertionSatisfied", "formula:assertionUnsatisfied"),
                )
                del _modelObjects[:]
            traceOf = "Value Assertion"
        if xpCtx.formulaOptions.traceVariableSetExpressionResult:
            label = varSet.logLabel()
            expression = cast("ModelFormula | ModelValueAssertion", varSet).expression
            xpCtx.modelXbrl.info(
                "formula:trace",
                _("%(variableSetType)s %(xlinkLabel)s{0} \nExpression: %(expression)s \nEvaluated: %(evaluatedExpression)s \nResult: %(result)s").format(
                    " \n%(label)s" if label else "",
                ),
                modelObject=varSet,
                variableSetType=traceOf,
                xlinkLabel=varSet.xlinkLabel,
                label=label,
                result=result,
                expression=expression,
                evaluatedExpression="".join(
                    xpCtx.traceEffectiveVariableValue(varSet, expr)  # type: ignore[misc]
                    for grp in expressionVariablesPattern.findall(expression)
                    for expr in grp
                ),
            )
        if isinstance(varSet, ModelFormula) and varSet.outputInstanceQname in xpCtx.inScopeVars:
            newFact = produceOutputFact(xpCtx, varSet, result)
        else:
            newFact = None
        if varSet.hasConsistencyAssertion:
            from arelle.formula import FormulaConsisAsser

            FormulaConsisAsser.evaluate(xpCtx, varSet, newFact)

        if xpCtx.formulaOptions.timeVariableSetEvaluation:
            varSet.evaluationNumber += 1
            now = time.time()
            xpCtx.modelXbrl.info(
                "formula:time",
                _("Variable set %(xlinkLabel)s completed evaluation %(count)s: %(time)s sec"),
                modelObject=varSet,
                xlinkLabel=varSet.xlinkLabel,
                count=varSet.evaluationNumber,
                time=format_string(xpCtx.modelXbrl.modelManager.locale, "%.3f", now - varSet.timeEvaluationStarted),
            )
            varSet.timeEvaluationStarted = now
        if xpCtx.isRunTimeExceeded:
            raise XPathContext.RunTimeExceededException()

        # do dependent variable scope relationships
        for varScopeRel in xpCtx.modelXbrl.relationshipSet(XbrlConst.variablesScope).fromModelObject(varSet):
            try:
                resultQname = varScopeRel.variableQname
                dependentVarSet = cast(ModelVariableSet, varScopeRel.toModelObject)
                if not resultQname:
                    evaluate(xpCtx, dependentVarSet, True, uncoveredAspectFacts)
                    continue

                vb = VariableBinding(xpCtx, varScopeRel)
                vb.yieldedEvaluation = result
                vb.yieldedFact = newFact
                hadInScopeVar = resultQname in xpCtx.inScopeVars
                overriddenInScopeVar: Any = xpCtx.inScopeVars.get(resultQname)
                overriddenVarBinding = xpCtx.varBindings.get(resultQname)
                xpCtx.inScopeVars[resultQname] = result
                xpCtx.varBindings[resultQname] = vb
                try:
                    evaluate(xpCtx, dependentVarSet, True, uncoveredAspectFacts)
                finally:
                    if hadInScopeVar:
                        xpCtx.inScopeVars[resultQname] = overriddenInScopeVar
                    else:
                        xpCtx.inScopeVars.pop(resultQname, None)
                    if overriddenVarBinding is not None:
                        xpCtx.varBindings[resultQname] = overriddenVarBinding
                    else:
                        xpCtx.varBindings.pop(resultQname, None)
                    vb.close()  # dereference
            except XPathContext.XPathException as err:
                xpCtx.modelXbrl.error(
                    err.code,
                    _("Variable set chained in scope of variable set %(variableset)s \nException: \n%(error)s"),
                    modelObject=(varSet, varScopeRel.toModelObject),
                    variableSet=varSet.logLabel(),
                    error=err.message,
                )


def factVarsExistAndAllHaveFallenBack(xpCtx: XPathContext.XPathContext) -> bool:
    thereIsAFactVariable = False
    for vb in xpCtx.varBindings.values():
        if vb.isFactVar:
            thereIsAFactVariable = True
            if not vb.isFallback:
                return False
    return thereIsAFactVariable


def evaluateVariableSetPreconditions(xpCtx: XPathContext.XPathContext, varSet: ModelVariableSet) -> bool:
    for precondition in varSet.preconditions:
        result = precondition.evalTest(xpCtx)
        if xpCtx.formulaOptions.traceVariableSetExpressionResult:
            xpCtx.modelXbrl.info(
                "formula:trace",
                _("Variable set %(xlinkLabel)s \nPrecondition %(precondition)s \nResult: %(result)s"),
                modelObject=varSet,
                xlinkLabel=varSet.xlinkLabel,
                precondition=precondition.xlinkLabel,
                result=result,
            )
        if not result:  # precondition blocks evaluation
            return False
    return True


def bindVariables(
        xpCtx: XPathContext.XPathContext,
        varSet: ModelVariableSet,
        varIndex: int,
        cachedFilteredFacts: CachedFilteredFacts,
        uncoveredAspectFacts: UncoveredAspectFacts,
    ) -> None:
    varRel = varSet.orderedVariableRelationships[varIndex]
    varQname = cast(QName, varRel.variableQname)
    vb = VariableBinding(xpCtx, varRel)
    var = vb.var
    if vb.isFactVar:
        bindFactVariable(xpCtx, varSet, cachedFilteredFacts, uncoveredAspectFacts, varQname, vb)
    elif vb.isGeneralVar:  # general variable
        contextItem: Any
        if var.fromInstanceQnames:
            contextItem = [
                inst.modelDocument.targetXbrlRootElement  # type: ignore[union-attr]
                for qn in var.fromInstanceQnames
                for instSeq in (xpCtx.inScopeVars[qn],)
                for inst in (instSeq if isinstance(instSeq, (list, tuple)) else (instSeq,))
            ]
        else:
            contextItem = cast("ModelDocument", xpCtx.modelXbrl.modelDocument).targetXbrlRootElement  # default is standard input instance
        vb.values = xpCtx.flattenSequence(xpCtx.evaluate(var.selectProg, contextItem=contextItem))
        if xpCtx.formulaOptions.traceVariableExpressionResult:
            xpCtx.modelXbrl.info(
                "formula:trace",
                _("General Variable %(variable)s: select result %(result)s"),
                modelObject=var,
                variable=varQname,
                result=str(vb.values),
            )
    elif vb.isParameter:
        vb.parameterValue = xpCtx.inScopeVars.get(var.parameterQname)
    # recurse partitions, preserve overlaid var bindings and inScopeVars
    overriddenVarBinding = xpCtx.varBindings.get(varQname)
    xpCtx.varBindings[varQname] = vb
    try:
        for evaluationResult in vb.evaluationResults:
            hadInScopeVar = varQname in xpCtx.inScopeVars
            overriddenInScopeVar: Any = xpCtx.inScopeVars.get(varQname)
            xpCtx.inScopeVars[varQname] = evaluationResult
            evaluationContributedUncoveredAspects: dict[AspectKey, ModelFact | str | None] = {}
            # restore bindings in finally so an exception (e.g. an XPath error) doesn't leave stale values in scope
            try:
                if vb.isFactVar and not vb.isFallback:
                    # cache uncoveredAspect facts for nested evaluations
                    for aspect in (vb.aspectsDefined | vb.aspectsCovered):
                        # covered aspects may not be defined e.g., test 12062 v11, undefined aspect is a complemented aspect
                        if uncoveredAspectFacts.get(aspect) is None:
                            evaluationContributedUncoveredAspects[aspect] = uncoveredAspectFacts.get(aspect, "none")
                            uncoveredAspectFacts[aspect] = None if vb.hasAspectValueCovered(aspect) else vb.yieldedFact
                if xpCtx.formulaOptions.traceVariableFiltersResult:
                    xpCtx.modelXbrl.info(
                        "formula:trace",
                        _("%(variableType)s %(variable)s: bound value %(result)s"),
                        modelObject=var,
                        variableType=vb.resourceElementName,
                        variable=varQname,
                        result=str(evaluationResult),
                    )
                if xpCtx.isRunTimeExceeded:
                    raise XPathContext.RunTimeExceededException()
                if xpCtx.isVariableSetRunTimeExceeded:
                    raise XPathContext.VariableSetRunTimeExceededException()
                evaluateVar(xpCtx, varSet, varIndex + 1, cachedFilteredFacts, uncoveredAspectFacts)
            finally:
                if hadInScopeVar:
                    xpCtx.inScopeVars[varQname] = overriddenInScopeVar
                else:
                    xpCtx.inScopeVars.pop(varQname, None)
                for aspect, priorFact in evaluationContributedUncoveredAspects.items():
                    if priorFact == "none":
                        del uncoveredAspectFacts[aspect]
                    else:
                        uncoveredAspectFacts[aspect] = cast("ModelFact | None", priorFact)
    finally:
        xpCtx.varBindings.pop(varQname, None)
        vb.close()  # dereference
        if overriddenVarBinding is not None:
            xpCtx.varBindings[varQname] = overriddenVarBinding


def bindFactVariable(
        xpCtx: XPathContext.XPathContext,
        varSet: ModelVariableSet,
        cachedFilteredFacts: CachedFilteredFacts,
        uncoveredAspectFacts: UncoveredAspectFacts,
        varQname: QName,
        vb: VariableBinding,
    ) -> None:
    var = vb.var
    vb.aspectsDefined = set(aspectModels[varSet.aspectModel])  # type: ignore[index]  # has to be a mutable set
    vb.values = None
    varHasNoVariableDependencies = var.hasNoVariableDependencies
    varHasNilFacts = var.nils == "true"
    facts: Facts
    if varHasNoVariableDependencies and varQname in cachedFilteredFacts:
        facts, vb.aspectsDefined, vb.aspectsCovered = cachedFilteredFacts[varQname]
        if xpCtx.formulaOptions.traceVariableFilterWinnowing:
            xpCtx.modelXbrl.info(
                "formula:trace",
                _("Fact Variable %(variable)s: start with %(factCount)s facts previously cached after explicit filters"),
                modelObject=var,
                variable=varQname,
                factCount=len(facts),
            )
    else:
        if var.fromInstanceQnames:
            # multi instance vars or non-var-dependent variables
            groupFilteredFactsKey = "grp:" + str(varQname)
        elif varHasNilFacts:
            groupFilteredFactsKey = "grp:stdInstWithNils"
        else:
            groupFilteredFactsKey = "grp:stdInstNonNil"
        if groupFilteredFactsKey in cachedFilteredFacts:
            facts = cachedFilteredFacts[groupFilteredFactsKey]
            if xpCtx.formulaOptions.traceVariableFilterWinnowing:
                xpCtx.modelXbrl.info(
                    "formula:trace",
                    _("Fact Variable %(variable)s: start with %(factCount)s facts previously cached before variable filters"),
                    modelObject=var,
                    variable=varQname,
                    factCount=len(facts),
                )
        else:
            facts = set.union(*[
                (inst.factsInInstance if varHasNilFacts else inst.nonNilFactsInInstance)
                for inst in vb.instances
            ])
            if xpCtx.formulaOptions.traceVariableFilterWinnowing:
                xpCtx.modelXbrl.info(
                    "formula:trace",
                    _("Fact Variable %(variable)s filtering: start with %(factCount)s facts"),
                    modelObject=var,
                    variable=varQname,
                    factCount=len(facts),
                )

            facts = filterFacts(xpCtx, vb, facts, varSet.groupFilterRelationships, "group")

            vb.aspectsCovered.clear()  # group boolean sub-filters may have covered aspects
            cachedFilteredFacts[groupFilteredFactsKey] = facts

        # also finds covered aspects (except aspect cover filter dims, not known until after this complete pass)
        facts = filterFacts(xpCtx, vb, cast("set[ModelFact]", facts), var.filterRelationships, None)

        # adding dim aspects must be done after explicit filterin
        for fact in facts:
            if fact.isItem and fact.context is not None:
                vb.aspectsDefined |= fact.context.dimAspects(xpCtx.defaultDimensionAspects)
        # filters need to know what dims are covered
        coverAspectCoverFilterDims(xpCtx, vb, var.filterRelationships)
        if varHasNoVariableDependencies:
            cachedFilteredFacts[varQname] = (facts, vb.aspectsDefined, vb.aspectsCovered)
    considerFallback = bool(var.fallbackValueProg)
    if varSet.implicitFiltering == "true":
        if any((_vb.isFactVar and not _vb.isFallback) for _vb in xpCtx.varBindings.values()):
            factCount = len(facts)
            facts = implicitFilter(xpCtx, vb, facts, uncoveredAspectFacts)

            if (
                    considerFallback
                    and varHasNoVariableDependencies
                    and factCount
                    and len(facts) > 0
                    and len(xpCtx.varBindings) > 1
            ):
                numVbAspectsdDefined = len(vb.aspectsDefined)
                numNotCompletlyDefinedBindings = 0
                for _vb in xpCtx.varBindings.values():
                    num_VbAspectsdDefined = len(_vb.aspectsDefined)
                    if num_VbAspectsdDefined != numVbAspectsdDefined:
                        if numVbAspectsdDefined > num_VbAspectsdDefined:
                            if _vb.aspectsDefined.issubset(vb.aspectsDefined):
                                pass
                            else:
                                numNotCompletlyDefinedBindings += 1
                                break
                        else:
                            numNotCompletlyDefinedBindings += 1
                            break
                if numNotCompletlyDefinedBindings == 0:
                    considerFallback = False
                else:
                    if all(
                            len(_vb.aspectsDefined) == numVbAspectsdDefined
                            for _vb in xpCtx.varBindings.values()
                    ):
                        considerFallback = False

    # If every other fact variable depends on this one, a matching fact makes the fallback redundant.
    if considerFallback and facts and not hasFactVariableIndependentOf(varSet, varQname):
        considerFallback = False

    vb.facts = facts
    if xpCtx.formulaOptions.traceVariableFiltersResult:
        xpCtx.modelXbrl.info(
            "formula:trace",
            _("Fact Variable %(variable)s: filters result %(result)s"),
            modelObject=var,
            variable=varQname,
            result=str(vb.facts),
        )
    if considerFallback:
        vb.values = xpCtx.evaluate(var.fallbackValueProg)
        if xpCtx.formulaOptions.traceVariableExpressionResult:
            xpCtx.modelXbrl.info(
                "formula:trace",
                _("Fact Variable %(variable)s: fallbackValue result %(result)s"),
                modelObject=var,
                variable=varQname,
                result=str(vb.values),
            )


def hasFactVariableIndependentOf(varSet: ModelVariableSet, varQname: QName) -> bool:
    for rel in varSet.orderedVariableRelationships:
        if rel.variableQname == varQname:
            continue
        other = rel.toModelObject
        if isinstance(other, ModelFactVariable) and varQname not in other.variableRefs():
            return True
    return False


def filterFacts(
        xpCtx: XPathContext.XPathContext,
        vb: VariableBinding,
        facts: set[ModelFact],
        filterRelationships: Iterable[ModelRelationship],
        filterType: str | None,
    ) -> set[ModelFact]:
    typeLbl = filterType + " " if filterType else ""
    orFilter = filterType == "or"
    groupFilter = filterType == "group"
    factSet: set[ModelFact] = set()
    for varFilterRel in filterRelationships:
        _filter = varFilterRel.toModelObject
        if isinstance(_filter, ModelFilter):  # relationship not constrained to real filters
            result = _filter.filter(xpCtx, vb, facts, varFilterRel.isComplemented)
            if xpCtx.formulaOptions.traceVariableFilterWinnowing:
                xpCtx.modelXbrl.info(
                    "formula:trace",
                    _("Fact Variable %(variable)s %(filterType)s %(filter)s filter %(xlinkLabel)s passes %(factCount)s facts"),
                    modelObject=vb.var,
                    variable=vb.qname,
                    filterType=typeLbl,
                    filter=_filter.localName,
                    xlinkLabel=_filter.xlinkLabel,
                    factCount=len(result),
                )
            if orFilter:
                factSet |= result
            else:
                facts = result
            if not groupFilter and varFilterRel.isCovered:  # block boolean group filters that have cover in subnetworks
                vb.aspectsCovered |= _filter.aspectsCovered(vb)
    if orFilter:
        return factSet
    else:
        return facts


def coverAspectCoverFilterDims(
        xpCtx: XPathContext.XPathContext,
        vb: VariableBinding,
        filterRelationships: Iterable[ModelRelationship]
    ) -> None:
    for varFilterRel in filterRelationships:
        _filter = varFilterRel.toModelObject
        if isinstance(_filter, ModelAspectCover):  # relationship not constrained to real filters
            if varFilterRel.isCovered:
                vb.aspectsCovered |= _filter.dimAspectsCovered(vb)
        elif isinstance(_filter, ModelBooleanFilter) and varFilterRel.isCovered:
            coverAspectCoverFilterDims(xpCtx, vb, _filter.filterRelationships)


def isVbTupleWithOnlyAnUncoveredDimension(
        xpCtx: XPathContext.XPathContext,
        vb: VariableBinding,
        facts: Iterable[ModelFact]
    ) -> bool:
    # check for special cases (tuple with uncovered dimension matched to anything else)
    vbUncoveredAspects = (vb.aspectsDefined | xpCtx.dimensionsAspectUniverse) - vb.aspectsCovered - {Aspect.DIMENSIONS}
    # check if current vb is a tuple with an aspect universe dimension uncovered (46220 v14)
    return bool(
        vbUncoveredAspects
        and all(isinstance(a, QName) for a in vbUncoveredAspects)
        and all(f.isTuple for f in facts)
    )


def implicitFilter(
        xpCtx: XPathContext.XPathContext,
        vb: VariableBinding,
        facts: Facts,
        uncoveredAspectFacts: UncoveredAspectFacts,
    ) -> Facts:
    # determine matchable aspects
    aspects = (vb.aspectsDefined | uncoveredAspectFacts.keys()) - vb.aspectsCovered - {Aspect.DIMENSIONS}
    if not aspects:
        if isVbTupleWithOnlyAnUncoveredDimension(xpCtx, vb, facts):
            return []  # matching a tuple with an existing uncovered dimension to items
        # no matchable aspects
        return facts  # nothing gets implicitly matched

    # check for prior vb a tuple with an aspect universe dimension uncovered (46220 v14)
    if len(xpCtx.varBindings) == 1:
        f = uncoveredAspectFacts.get(Aspect.DIMENSIONS)
        if (
            isinstance(f, ModelFact)
            and f.isTuple
            and all(f is None for a, f in uncoveredAspectFacts.items() if a != Aspect.DIMENSIONS)
        ):
            if isVbTupleWithOnlyAnUncoveredDimension(xpCtx, next(iter(xpCtx.varBindings.values())), (f,)):
                return []  # matching a tuple with an existing uncovered dimension to items
            return facts  # no  aspect to implicitly match on

    _facts: Facts
    if xpCtx.formulaOptions.traceVariableFilterWinnowing:  # trace shows by aspect by bound variable match
        _facts = facts
        for aspect in aspects:
            if uncoveredAspectFacts.get(aspect, "none") is not None:
                _facts = [
                    fact for fact in _facts
                    if aspectMatches(xpCtx, uncoveredAspectFacts.get(aspect), fact, aspect)
                ]
                a = str(aspect) if isinstance(aspect, QName) else Aspect.label[aspect]
                xpCtx.modelXbrl.info(
                    "formula:trace",
                    _("Fact Variable %(variable)s implicit filter %(aspect)s passes %(factCount)s facts"),
                    modelObject=vb.var,
                    variable=vb.qname,
                    aspect=a,
                    factCount=len(facts),
                )
                if len(_facts) == 0:
                    break
    else:
        testableAspectFacts: defaultdict[ModelFact | None, set[AspectKey]] = defaultdict(set)
        for aspect in aspects:
            if uncoveredAspectFacts.get(aspect, "none") is not None:
                testableAspectFacts[uncoveredAspectFacts.get(aspect)].add(aspect)

        if testableAspectFacts:
            # not tracing, do bulk aspect filtering
            _facts = [
                fact
                for fact in facts
                if all(
                    aspectsMatch(xpCtx, uncoveredAspectFact, fact, aspects)
                    for uncoveredAspectFact, aspects in testableAspectFacts.items()
                )
            ]
        else:
            _facts = facts

    return _facts


def aspectsMatch(
        xpCtx: XPathContext.XPathContext,
        fact1: ModelFact | None,
        fact2: ModelFact | None,
        aspects: Iterable[AspectKey]
    ) -> bool:
    # If facts are the same object, all aspects must match.
    if fact1 is not None and fact1 is fact2:
        return True
    factAspectsCache = xpCtx.factAspectsCache
    cachedEvaluationsByAspect = factAspectsCache.evaluations(fact1, fact2)
    uncachedAspects: Iterable[AspectKey]
    if cachedEvaluationsByAspect is None:
        uncachedAspects = aspects
    else:
        uncachedAspects = []
        for aspect in aspects:
            matches = cachedEvaluationsByAspect[aspect]
            if matches is False:
                # Short circuit checking other aspects if any have already been evaluated to not match.
                return False
            if matches is None:
                uncachedAspects.append(aspect)
    if uncachedAspects and fact1 is not None and fact2 is not None:
        c1 = fact1.context
        if c1 is not None and c1 is fact2.context:
            uncachedAspects = [
                a for a in uncachedAspects
                if a not in aspectContextAspects
                # context derived dimension aspects are QNames
                and not isinstance(a, QName)
            ]
            if not uncachedAspects:
                return True
    prioritizedAspectCache = factAspectsCache.prioritizedAspects
    prioritizedAspects = sorted(uncachedAspects, key=lambda a: a not in prioritizedAspectCache)
    for aspect in prioritizedAspects:
        matches = aspectMatchesNoCache(xpCtx, fact1, fact2, aspect)
        if matches:
            factAspectsCache.cacheMatch(fact1, fact2, aspect)
        else:
            factAspectsCache.cacheNotMatch(fact1, fact2, aspect)
            return False
    return True


def aspectMatches(
        xpCtx: XPathContext.XPathContext,
        fact1: ModelFact | None,
        fact2: ModelFact | None,
        aspect: AspectKey
    ) -> bool:
    return aspectsMatch(xpCtx, fact1, fact2, [aspect])


def aspectMatchesNoCache(
        xpCtx: XPathContext.XPathContext,
        fact1: ModelFact | None,
        fact2: ModelFact | None,
        aspect: AspectKey
    ) -> bool:
    if fact1 is None:  # fallback (atomic) never matches any aspect
        return False
    if aspect == 1:  # Aspect.LOCATION:
        return (
            fact2 is not None
            and fact1.modelXbrl != fact2.modelXbrl
            or fact1.parentElement == fact2.parentElement  # type: ignore[union-attr]  # test deemed true for multi-instance comparisons
        )
    if aspect == 2:  # Aspect.CONCEPT:
        return fact2 is not None and fact1.qname == fact2.qname
    fact2 = cast("ModelFact", fact2)  # remaining aspect comparisons require fact2
    if fact1.isTuple or fact2.isTuple:
        return fact1.isTuple and fact2.isTuple  # only match the aspects both facts have
    if aspect == 5:  # Aspect.UNIT:
        u1 = fact1.unit
        u2 = fact2.unit if fact2 is not None else None
        if u1 is not None:
            return u1.isEqualTo(u2)
        return u2 is None

    # rest of comparisons are for context
    c1 = fact1.context
    c2 = fact2.context if fact2 is not None else None
    if c1 is None or (c2 is None and aspect != 10):
        return False  # something wrong, must be a context
    if c1 is c2:
        return True  # same context
    if not (isinstance(aspect, QName)):
        c2 = cast("ModelContext", c2)  # c2 may only be None for Aspect.DIMENSIONS, which no check below handles
        if aspect == 4:  # Aspect.PERIOD:
            return c1.isPeriodEqualTo(c2)
        if aspect == 3:  # Aspect.ENTITY_IDENTIFIER:
            return c1.isEntityIdentifierEqualTo(c2)
        if aspect == 6:  # Aspect.COMPLETE_SEGMENT:
            return XbrlUtil.nodesCorrespond(fact1.modelXbrl, c1.segment, c2.segment, dts2=fact2.modelXbrl)  # type: ignore[arg-type]
        if aspect == 7:  # Aspect.COMPLETE_SCENARIO:
            return XbrlUtil.nodesCorrespond(fact1.modelXbrl, c1.scenario, c2.scenario, dts2=fact2.modelXbrl)  # type: ignore[arg-type]
        if aspect == 8 or aspect == 9:  # aspect in (Aspect.NON_XDT_SEGMENT, Aspect.NON_XDT_SCENARIO):
            nXs1 = c1.nonDimValues(aspect)
            nXs2 = c2.nonDimValues(aspect)
            lXs1 = len(nXs1)
            lXs2 = len(nXs2)
            if lXs1 != lXs2:
                return False
            if lXs1 > 0:
                for i in range(lXs1):
                    if not XbrlUtil.nodesCorrespond(fact1.modelXbrl, nXs1[i], nXs2[i], dts2=fact2.modelXbrl):  # type: ignore[arg-type]
                        return False
            return True
    else:
        dimValue1 = c1.dimValue(aspect)
        if c2 is None:
            if dimValue1 is None:  # neither fact nor matching facts have this dimension aspect
                return True
            return False
        dimValue2 = c2.dimValue(aspect)
        if dimValue1 is dimValue2:
            return True
        if isinstance(dimValue1, ModelDimensionValue):
            if dimValue1.isExplicit:
                if isinstance(dimValue2, QName):
                    if dimValue1.memberQname != dimValue2:
                        return False
                elif isinstance(dimValue2, (ModelDimensionValue, DimValuePrototype)):
                    if dimValue2.isTyped:
                        return False
                    elif dimValue1.memberQname != dimValue2.memberQname:
                        return False
                elif dimValue2 is None:
                    return False
            elif dimValue1.isTyped:
                if isinstance(dimValue2, QName):
                    return False
                elif isinstance(dimValue2, (ModelDimensionValue, DimValuePrototype)):
                    if dimValue2.isExplicit:
                        return False
                    elif dimValue1.dimension.typedDomainElement in xpCtx.modelXbrl.modelFormulaEqualityDefinitions:  # type: ignore[attr-defined,union-attr]
                        equalityDefinition = xpCtx.modelXbrl.modelFormulaEqualityDefinitions[  # type: ignore[attr-defined]
                            dimValue1.dimension.typedDomainElement  # type: ignore[union-attr]
                        ]
                        return cast(bool, equalityDefinition.evalTest(xpCtx, fact1, fact2))
                    elif not XbrlUtil.nodesCorrespond(
                        fact1.modelXbrl,  # type: ignore[arg-type]
                        dimValue1.typedMember, dimValue2.typedMember, dts2=fact2.modelXbrl
                    ):
                        return False
                elif dimValue2 is None:
                    return False
        elif isinstance(dimValue1, QName):  # first dim is default value of an explicit dim
            if isinstance(dimValue2, QName):  # second dim is default value of an explicit dim
                # multi-instance does not consider member's qname here where it is a default
                # only check if qnames match if the facts are from same instance
                if fact1.modelXbrl == fact2.modelXbrl and dimValue1 != dimValue2:
                    return False
            elif isinstance(dimValue2, (ModelDimensionValue, DimValuePrototype)):
                if dimValue2.isTyped:
                    return False
                elif dimValue1 != dimValue2.memberQname:
                    return False
            elif dimValue2 is None:  # no dim aspect for fact 2
                if fact1.modelXbrl == fact2.modelXbrl:  # only allowed for multi-instance
                    return False
        elif dimValue1 is None:
            # absent dim member from fact1 allowed if fact2 is default in different instance
            if isinstance(dimValue2, QName):
                if fact1.modelXbrl == fact2.modelXbrl:
                    return False
            elif dimValue2 is not None:
                return False
            # else if both are None, matches True for single and multiple instance
    return True


def factsPartitions(
        xpCtx: XPathContext.XPathContext,
        facts: Iterable[ModelFact],
        aspects: Iterable[AspectKey]
    ) -> list[list[ModelFact]]:

    factsPartitions: list[list[ModelFact]] = []
    for fact in facts:
        matched = False
        for partition in factsPartitions:
            if aspectsMatch(xpCtx, fact, partition[0], aspects):
                partition.append(fact)
                matched = True
                break
        if not matched:
            factsPartitions.append([fact, ])
    return factsPartitions


def evaluationIsUnnecessary(thisEval: Evaluation, xpCtx: XPathContext.XPathContext) -> bool:
    otherEvals = xpCtx.evaluations
    if not otherEvals:
        return False

    otherEvalHashDicts = xpCtx.evaluationHashDicts
    if all(e is None for e in thisEval.values()):
        # evaluation not necessary, all fallen back
        return True
    nonNoneEvals = {
        vQn: vBoundFact
        for vQn, vBoundFact in thisEval.items()
        if vBoundFact is not None
    }
    # hash check if any hashes merit further look for equality
    otherEvalSets = [
        otherEvalHashDicts[vQn][hash(vBoundFact)]
        for vQn, vBoundFact in nonNoneEvals.items()
        if vQn in otherEvalHashDicts
        if hash(vBoundFact) in otherEvalHashDicts[vQn]
    ]
    if otherEvalSets:
        matchingEvals = [otherEvals[i] for i in set.intersection(*otherEvalSets)]
    else:
        matchingEvals = otherEvals
    # find set of vQn whose dependencies are fallen back in this eval but not others that match
    varBindings = xpCtx.varBindings
    vQnDependent = set(
        vQn
        for vQn in nonNoneEvals
        if vQn in varBindings
        and any(
            varBindings[varRefQn].isFallback
            and any(
                m[varRefQn] is not None
                for m in matchingEvals
            )
            for varRefQn in varBindings[vQn].var.variableRefs()
            if varRefQn in varBindings
        )
    )
    evalsNotDependent = [
        (vQn, vBoundFact)
        for vQn, vBoundFact in nonNoneEvals.items()
        if vQn not in vQnDependent
    ]
    # If any compared variable has an indexed hash not seen in prior
    # evaluations, no prior evaluation can match on all compared
    # variables simultaneously, so this evaluation is unique.
    for vQn, vBoundFact in evalsNotDependent:
        if vQn in otherEvalHashDicts and hash(vBoundFact) not in otherEvalHashDicts[vQn]:
            return False
    # detects evaluations which are not different (duplicate) and extra fallback evaluations
    # vBoundFact may be single fact or tuple of facts
    return any(
        all(
            vBoundFact == matchingEval[vQn]
            for vQn, vBoundFact in evalsNotDependent
        ) for matchingEval in matchingEvals
    )


def produceOutputFact(xpCtx: XPathContext.XPathContext, formula: ModelFormula, result: Any) -> ModelFact | None:
    priorErrorCount = len(xpCtx.modelXbrl.errors)
    isTuple = isinstance(formula, ModelTuple)
    # aspect values are XPath results, typed loosely
    entityIdentScheme: Any
    entityIdentValue: Any
    periodType: Any
    periodStart: Any
    periodEndInstant: Any
    multiplyBy: Any
    divideBy: Any
    dimAspects: Any
    segOCCs: Any
    scenOCCs: Any

    # assemble context
    conceptQname = formulaAspectValue(xpCtx, formula, Aspect.CONCEPT, "xbrlfe:missingConceptRule")
    if isinstance(conceptQname, VariableBindingError):
        xpCtx.modelXbrl.error(
            conceptQname.err,
            _("Formula %(label)s concept: %(concept)s"),
            modelObject=formula,
            label=formula.logLabel(),
            concept=conceptQname.msg,
        )
        modelConcept = None
    else:
        modelConcept = xpCtx.modelXbrl.qnameConcepts[conceptQname]
        if modelConcept is None or (not modelConcept.isTuple if isTuple else not modelConcept.isItem):
            xpCtx.modelXbrl.error(
                "xbrlfe:missingConceptRule",
                _("Formula %(label)s concept %(concept)s is not a %(element)s"),
                modelObject=formula,
                label=formula.logLabel(),
                concept=conceptQname,
                element=formula.localName,
            )

    outputLocation = formulaAspectValue(xpCtx, formula, Aspect.LOCATION_RULE, None)

    if not isTuple:
        # entity
        entityIdentScheme = formulaAspectValue(xpCtx, formula, Aspect.SCHEME, "xbrlfe:missingEntityIdentifierRule")
        if isinstance(entityIdentScheme, VariableBindingError):
            xpCtx.modelXbrl.error(
                str(entityIdentScheme),
                _("Formula %(label)s entity identifier scheme: %(scheme)s"),
                modelObject=formula,
                label=formula.logLabel(),
                scheme=entityIdentScheme.msg,
            )
            entityIdentValue = None
        else:
            entityIdentValue = formulaAspectValue(xpCtx, formula, Aspect.VALUE, "xbrlfe:missingEntityIdentifierRule")
            if isinstance(entityIdentValue, VariableBindingError):
                xpCtx.modelXbrl.error(
                    str(entityIdentScheme),
                    _("Formula %(label)s entity identifier value: %(entityIdentifier)s"),
                    modelObject=formula,
                    label=formula.logLabel(),
                    entityIdentifier=entityIdentValue.msg,
                )

        # period
        periodType = formulaAspectValue(xpCtx, formula, Aspect.PERIOD_TYPE, "xbrlfe:missingPeriodRule")
        periodStart = None
        periodEndInstant = None
        if isinstance(periodType, VariableBindingError):
            xpCtx.modelXbrl.error(
                str(periodType),
                _("Formula %(label)s period type: %(periodType)s"),
                modelObject=formula,
                label=formula.logLabel(),
                periodType=periodType.msg,
            )
        elif periodType == "instant":
            periodEndInstant = formulaAspectValue(xpCtx, formula, Aspect.INSTANT, "xbrlfe:missingPeriodRule")
            if isinstance(periodEndInstant, VariableBindingError):
                xpCtx.modelXbrl.error(
                    str(periodEndInstant),
                    _("Formula %(label)s period end: %(period)s"),
                    modelObject=formula,
                    label=formula.logLabel(),
                    period=periodEndInstant.msg,
                )
        elif periodType == "duration":
            periodStart = formulaAspectValue(xpCtx, formula, Aspect.START, "xbrlfe:missingPeriodRule")
            if isinstance(periodStart, VariableBindingError):
                xpCtx.modelXbrl.error(
                    str(periodStart),
                    _("Formula %(label)s period start: %(period)s"),
                    modelObject=formula,
                    label=formula.logLabel(),
                    period=periodStart.msg,
                )
            periodEndInstant = formulaAspectValue(xpCtx, formula, Aspect.END, "xbrlfe:missingPeriodRule")
            if isinstance(periodEndInstant, VariableBindingError):
                xpCtx.modelXbrl.error(
                    str(periodEndInstant),
                    _("Formula %(label)s period end: %(period)s"),
                    modelObject=formula,
                    label=formula.logLabel(),
                    period=periodEndInstant.msg,
                )

        # unit
        if modelConcept is not None and modelConcept.isNumeric:
            unitSource = formulaAspectValue(xpCtx, formula, Aspect.UNIT_MEASURES, None)
            multDivBy = formulaAspectValue(xpCtx, formula, Aspect.MULTIPLY_BY, "xbrlfe:missingUnitRule")
            if isinstance(multDivBy, VariableBindingError):
                xpCtx.modelXbrl.error(
                    str(multDivBy) if isinstance(multDivBy, VariableBindingError) else "xbrlfe:missingUnitRule",
                    _("Formula %(label)s unit: %(unit)s"),
                    modelObject=formula,
                    label=formula.logLabel(),
                    unit=multDivBy.msg,
                )
                multiplyBy = ()
                divideBy = ()  # prevent errors later if bad
            else:
                divMultBy = formulaAspectValue(xpCtx, formula, Aspect.DIVIDE_BY, "xbrlfe:missingUnitRule")
                if isinstance(divMultBy, VariableBindingError):
                    xpCtx.modelXbrl.error(
                        str(multDivBy) if isinstance(divMultBy, VariableBindingError) else "xbrlfe:missingUnitRule",
                        _("Formula %(label)s unit: %(unit)s"),
                        modelObject=formula,
                        label=formula.logLabel(),
                        unit=divMultBy.msg,
                    )
                    multiplyBy = ()
                    divideBy = ()  # prevent errors later if bad
                else:
                    multiplyBy = unitSource[0] + multDivBy[0] + divMultBy[1]
                    divideBy = unitSource[1] + multDivBy[1] + divMultBy[0]
                    # remove cancelling mult/div units
                    lookForCommonUnits = True
                    while lookForCommonUnits:
                        lookForCommonUnits = False
                        for commonUnit in multiplyBy:
                            if commonUnit in divideBy:
                                multiplyBy = tuple(u for u in multiplyBy if u != commonUnit)
                                divideBy = tuple(u for u in divideBy if u != commonUnit)
                                lookForCommonUnits = True
                                break
                    if len(multiplyBy) == 0:  # if no units add pure
                        if (
                            Aspect.MULTIPLY_BY not in formula.aspectValues
                            and Aspect.MULTIPLY_BY not in formula.aspectProgs
                            and Aspect.DIVIDE_BY not in formula.aspectValues
                            and Aspect.DIVIDE_BY not in formula.aspectProgs
                        ):
                            xpCtx.modelXbrl.error(
                                "xbrlfe:missingUnitRule",
                                _("Formula %(label)s"),
                                modelObject=formula,
                                label=formula.logLabel(),
                            )
                        multiplyBy = (XbrlConst.qnXbrliPure,)

        # dimensions
        segOCCs = []
        scenOCCs = []
        if formula.aspectModel == "dimensional":
            dimAspects = {}
            dimQnames = formulaAspectValue(xpCtx, formula, Aspect.DIMENSIONS, None)
            if dimQnames:
                for dimQname in dimQnames:
                    dimConcept = xpCtx.modelXbrl.qnameConcepts[dimQname]
                    dimErr = "xbrlfe:missing{0}DimensionRule".format(
                        "typed" if dimConcept is not None and dimConcept.isTypedDimension else "explicit"
                    )
                    dimValue = formulaAspectValue(xpCtx, formula, dimQname, dimErr)
                    if isinstance(dimValue, VariableBindingError):
                        xpCtx.modelXbrl.error(
                            dimErr,
                            _("Formula %(label)s dimension %(dimension)s: %(value)s"),
                            modelObject=formula,
                            label=formula.logLabel(),
                            dimension=dimQname,
                            value=dimValue.msg,
                        )
                    elif dimConcept.isTypedDimension:
                        if isinstance(dimValue, list):  # result of flatten, always a list
                            if len(dimValue) != 1 or not isinstance(dimValue[0], ModelObject):
                                xpCtx.modelXbrl.error(
                                    "xbrlfe:wrongXpathResultForTypedDimensionRule",
                                    _("Formula %(label)s dimension %(dimension)s value is not a node: %(value)s"),
                                    modelObject=formula,
                                    label=formula.logLabel(),
                                    dimension=dimQname,
                                    value=dimValue,
                                )
                                continue
                            dimValue = dimValue[0]
                        dimAspects[dimQname] = dimValue
                    elif dimValue is not None and xpCtx.modelXbrl.qnameDimensionDefaults.get(dimQname) != dimValue:
                        dimAspects[dimQname] = dimValue
            segOCCs = formulaAspectValue(xpCtx, formula, Aspect.NON_XDT_SEGMENT, None)
            scenOCCs = formulaAspectValue(xpCtx, formula, Aspect.NON_XDT_SCENARIO, None)
            for occElt in xpCtx.flattenSequence((segOCCs, scenOCCs)):
                if isinstance(occElt, ModelObject) and occElt.namespaceURI == XbrlConst.xbrldi:
                    xpCtx.modelXbrl.error(
                        "xbrlfe:badSubsequentOCCValue",
                        _("Formula %(label)s OCC element %(occ)s covers a dimensional aspect"),
                        modelObject=(formula, occElt),
                        label=formula.logLabel(),
                        occ=occElt.elementQname,
                    )
        else:
            dimAspects = None  # non-dimensional
            segOCCs = formulaAspectValue(xpCtx, formula, Aspect.COMPLETE_SEGMENT, None)
            scenOCCs = formulaAspectValue(xpCtx, formula, Aspect.COMPLETE_SCENARIO, None)

    if priorErrorCount < len(xpCtx.modelXbrl.errors):
        return None  # had errors, don't produce output fact

    # does context exist in out instance document
    outputInstanceQname = cast(QName, formula.outputInstanceQname)
    outputXbrlInstance = cast("ModelXbrl", xpCtx.inScopeVars[outputInstanceQname])
    xbrlElt = cast("ModelDocument", outputXbrlInstance.modelDocument).targetXbrlRootElement

    # in source instance document
    newFact: ModelFact | None = None
    if isTuple:
        newFact = outputXbrlInstance.createFact(  # type: ignore[assignment]
            conceptQname,
            parent=outputLocation,
            afterSibling=xpCtx.outputLastFact.get(outputInstanceQname),
        )
    else:
        modelConcept = cast("ModelConcept", modelConcept)
        # add context
        prevCntx = outputXbrlInstance.matchContext(
            entityIdentScheme,
            entityIdentValue,
            periodType,
            periodStart,
            periodEndInstant,
            dimAspects,
            segOCCs,
            scenOCCs,
        )
        if prevCntx is not None:
            cntxId = prevCntx.id
        else:
            newCntxElt = cast("ModelContext", outputXbrlInstance.createContext(
                entityIdentScheme,
                entityIdentValue,
                periodType,
                periodStart,
                periodEndInstant,
                conceptQname,
                dimAspects,
                segOCCs,
                scenOCCs,
                afterSibling=xpCtx.outputLastContext.get(outputInstanceQname),
                beforeSibling=xpCtx.outputFirstFact.get(outputInstanceQname),
            ))
            cntxId = newCntxElt.id
            xpCtx.outputLastContext[outputInstanceQname] = newCntxElt
        # does unit exist

        # add unit
        if modelConcept.isNumeric:
            prevUnit = outputXbrlInstance.matchUnit(multiplyBy, divideBy)
            if prevUnit is not None:
                unitId = prevUnit.id
            else:
                newUnitElt = cast("ModelUnit", outputXbrlInstance.createUnit(
                    multiplyBy,
                    divideBy,
                    afterSibling=xpCtx.outputLastUnit.get(outputInstanceQname),
                    beforeSibling=xpCtx.outputFirstFact.get(outputInstanceQname),
                ))
                unitId = newUnitElt.id
                xpCtx.outputLastUnit[outputInstanceQname] = newUnitElt

        # add fact
        attrs: list[tuple[str | QName, Any]] = [("contextRef", cntxId)]
        precision = None
        decimals = None
        if modelConcept.isNumeric:
            attrs.append(("unitRef", unitId))
        value = formula.evaluate(xpCtx)
        valueSeqLen = len(value)
        if valueSeqLen > 1:
            xpCtx.modelXbrl.error(
                "xbrlfe:nonSingletonOutputValue",
                _("Formula %(label)s value is a sequence of length %(valueSequenceLength)s"),
                modelObject=formula,
                label=formula.logLabel(),
                valueSequenceLength=valueSeqLen,
            )
        else:
            if valueSeqLen == 0:  # xsi:nil if no value
                attrs.append((XbrlConst.qnXsiNil, "true"))
                v = None
            else:
                # add precision/decimals for non-fraction numerics
                if modelConcept.isNumeric and not modelConcept.isFraction:
                    if formula.hasDecimals:
                        decimals = formula.evaluateRule(xpCtx, Aspect.DECIMALS)
                        attrs.append(("decimals", decimals))
                    else:
                        if formula.hasPrecision:
                            precision = formula.evaluateRule(xpCtx, Aspect.PRECISION)
                        else:
                            precision = 0
                        attrs.append(("precision", precision))

                x = value[0]
                if isinstance(x, float):
                    if (
                        isnan(x)
                        or (precision and (isinf(precision) or precision == 0))
                        or (decimals and isinf(decimals))
                    ):
                        v = xsString(xpCtx, None, x)
                    elif decimals is not None:
                        v = "%.*f" % (int(decimals), x)
                    elif precision is not None and precision != 0:
                        a = fabs(x)
                        log = log10(a) if a != 0 else 0
                        v = "%.*f" % (int(precision) - int(log) - (1 if a >= 1 else 0), x)
                    else:  # no implicit precision yet
                        v = xsString(xpCtx, None, x)
                elif isinstance(x, Decimal):
                    if (
                        x.is_nan()
                        or (precision and (isinf(precision) or precision == 0))
                        or (decimals and isinf(decimals))
                    ):
                        v = xsString(xpCtx, None, x)
                    elif decimals is not None:
                        v = "%.*f" % (int(decimals), x)
                    elif precision is not None and precision != 0:
                        aDec = x.copy_abs()
                        logDec = aDec.log10() if aDec != 0 else 0
                        v = "%.*f" % (int(precision) - int(logDec) - (1 if aDec >= 1 else 0), x)
                    else:  # no implicit precision yet
                        v = xsString(xpCtx, None, x)
                elif isinstance(x, QName):
                    v = XmlUtil.addQnameValue(xbrlElt, x)
                elif isinstance(x, datetime.datetime):
                    v = XmlUtil.dateunionValue(x)
                else:
                    v = xsString(xpCtx, None, x)
            newFact = outputXbrlInstance.createFact(  # type: ignore[assignment]
                conceptQname,
                attributes=attrs,
                text=v,
                parent=outputLocation,
                afterSibling=xpCtx.outputLastFact.get(outputInstanceQname),
            )
    if newFact is not None:
        xpCtx.outputLastFact[outputInstanceQname] = newFact
        if outputInstanceQname not in xpCtx.outputFirstFact:
            xpCtx.outputFirstFact[outputInstanceQname] = newFact
    return newFact


def formulaAspectValue(
        xpCtx: XPathContext.XPathContext,
        formula: ModelFormula,
        aspect: AspectKey,
        srcMissingErr: str | None
    ) -> Any:
    ruleValue = formula.evaluateRule(xpCtx, aspect)

    if ruleValue is not None:
        if aspect in (
            Aspect.CONCEPT,
            Aspect.VALUE,
            Aspect.SCHEME,
            Aspect.PERIOD_TYPE,
            Aspect.START,
            Aspect.END,
            Aspect.INSTANT,
        ):
            return ruleValue
        if isinstance(aspect, QName) and ruleValue != XbrlConst.qnFormulaDimensionSAV:
            return ruleValue

    aspectSourceValue: Any
    sourceQname = formula.source(aspect)
    formulaUncovered = sourceQname == XbrlConst.qnFormulaUncovered
    if aspect == Aspect.LOCATION_RULE and sourceQname is None:
        outputInstance = cast("ModelXbrl", xpCtx.inScopeVars[cast(QName, formula.outputInstanceQname)])
        return cast("ModelDocument", outputInstance.modelDocument).targetXbrlRootElement
    elif aspect == Aspect.DIMENSIONS and formulaUncovered:
        aspectSourceValue = set()  # union of uncovered dimensions, all variables
    elif srcMissingErr is None:
        aspectSourceValue = None  # important for dimensions, missing is not an error
    elif formulaUncovered:
        if isinstance(aspect, QName):  # absent uncovered dimension is ok, just not copied to output OCC
            aspectSourceValue = None
        else:
            aspectSourceValue = xbrlfe_undefinedSAV  # other then dimensions, absent is an error

    else:
        aspectSourceValue = VariableBindingError(
            srcMissingErr,
            _("neither source {0}, nor an aspect rule, were found.").format(
                sourceQname if sourceQname else ""
            ),
        )
    for vb in xpCtx.varBindings.values():
        if vb.isFactVar and not vb.isFallback:
            if aspect == Aspect.DIMENSIONS and formulaUncovered:
                aspectSourceValue |= vb.aspectValue(aspect)
            elif formulaUncovered and vb.hasAspectValueUncovered(aspect):
                aspectSourceValue = vb.aspectValue(aspect)
                break
            elif sourceQname == vb.qname:
                if not vb.isBindAsSequence or vb.hasAspectValueUncovered(aspect):
                    aspectSourceValue = vb.aspectValue(aspect)
                else:
                    aspectSourceValue = VariableBindingError(
                        "xbrlfe:sequenceSAVConflicts",
                        _("source, {0}, contains the QName of a fact variable that binds as a sequence where that fact's aspect rule covers this filtered aspect").format(sourceQname),
                    )
                break
        elif aspect == Aspect.LOCATION_RULE and sourceQname == vb.qname:
            aspectSourceValue = vb.aspectValue(aspect)
            break

    # modify by any specific rules
    if aspect in (
        Aspect.CONCEPT,
        Aspect.LOCATION_RULE,
        Aspect.VALUE,
        Aspect.SCHEME,
        Aspect.PERIOD_TYPE,
        Aspect.START,
        Aspect.END,
        Aspect.INSTANT,
    ) or isinstance(aspect, QName):
        return aspectSourceValue
    elif aspect == Aspect.UNIT_MEASURES:
        augment = formula.evaluateRule(xpCtx, Aspect.AUGMENT)
        if aspectSourceValue and (not augment or augment == "true"):  # true is the default behavior
            return aspectSourceValue
        else:
            return (), ()
    elif aspect in (Aspect.MULTIPLY_BY, Aspect.DIVIDE_BY):
        if sourceQname and aspectSourceValue:
            return aspectSourceValue
        else:
            return ruleValue, ()
    elif aspect == Aspect.DIMENSIONS:
        if aspectSourceValue is None:
            aspectSourceValue = set()
        if ruleValue is None:
            ruleValueSet = set()
        else:
            ruleValueSet = set(ruleValue)
        omitDims = formula.evaluateRule(xpCtx, Aspect.OMIT_DIMENSIONS)
        if omitDims is None:
            omitDimsSet = set()
        else:
            omitDimsSet = set(omitDims)
        return (aspectSourceValue | ruleValueSet) - omitDimsSet
    elif isinstance(aspect, QName):
        return aspectSourceValue
    elif aspect in (
        Aspect.COMPLETE_SEGMENT,
        Aspect.COMPLETE_SCENARIO,
        Aspect.NON_XDT_SEGMENT,
        Aspect.NON_XDT_SCENARIO,
    ):
        occFragments: list[Any] = []
        occEmpty = ruleValue and ruleValue[0] == XbrlConst.qnFormulaOccEmpty
        if not occEmpty and aspectSourceValue:
            occFragments.extend(aspectSourceValue)
        if ruleValue:
            occFragments.extend(ruleValue[1 if occEmpty else 0 :])
        return occFragments

    return None


def uncoveredAspectValue(xpCtx: XPathContext.XPathContext, aspect: AspectKey) -> Any:
    for vb in xpCtx.varBindings.values():
        if vb.isFactVar and not vb.isFallback and vb.hasAspectValueUncovered(aspect):
            return vb.aspectValue(aspect)
    return None


def variableBindingIsFallback(xpCtx: XPathContext.XPathContext, variableQname: QName) -> bool:
    for vb in xpCtx.varBindings.values():
        if vb.qname == variableQname:
            return vb.isFactVar and vb.isFallback
    return False


def uncoveredVariableSetAspects(xpCtx: XPathContext.XPathContext) -> set[AspectKey]:
    aspectsDefined: set[AspectKey] = set()
    aspectsCovered: set[AspectKey] = set()
    for vb in xpCtx.varBindings.values():
        if vb.isFactVar and not vb.isFallback:
            aspectsCovered |= vb.aspectsCovered
            aspectsDefined |= vb.aspectsDefined
    return aspectsDefined - aspectsCovered


class VariableBindingError:
    def __init__(self, err: str, msg: str | None = None) -> None:
        self.err = err
        self.msg = msg

    def __repr__(self) -> str:
        return self.err


def orderAspects(aspects: Iterable[AspectKey]) -> list[AspectKey]:
    # this order should respect the "likelyhood of short circuiting aspect match tests" (see ModelFormulaObject.aspectModels["dimensional"] )
    # a list is returned from an input set
    d: dict[str, AspectKey] = {}
    for aspect in aspects:
        if isinstance(aspect, QName):
            d[aspect.localName] = aspect
        else:
            d[str(aspect)] = aspect
    result = []
    for key in sorted(d.keys()):
        result.append(d[key])
    return result


xbrlfe_undefinedSAV = VariableBindingError("xbrlfe:undefinedSAV")


class VariableBinding:
    qname: QName | None
    var: Any
    aspectsDefined: set[AspectKey]
    aspectsCovered: set[AspectKey]
    facts: Facts
    values: Any
    parameterValue: Any
    yieldedFact: ModelFact | None
    yieldedFactContext: ModelContext | None
    yieldedEvaluation: Any

    def __init__(
            self,
            xpCtx: XPathContext.XPathContext,
            varRel: ModelRelationship | None = None,
            boundFact: ModelFact | None = None,
        ) -> None:
        self.xpCtx = xpCtx
        if varRel is not None:
            self.qname = varRel.variableQname
            self.var = varRel.toModelObject
        else:
            self.qname = self.var = None
        self.aspectsDefined = set()
        self.aspectsCovered = set()
        self.isFactVar = isinstance(self.var, ModelFactVariable)
        self.isGeneralVar = isinstance(self.var, ModelGeneralVariable)
        self.isParameter = isinstance(self.var, ModelParameter)
        self.isFormulaResult = isinstance(self.var, ModelFormula)
        self.isBindAsSequence = self.var.bindAsSequence == "true" if isinstance(self.var, ModelVariable) else False
        self.yieldedFact = boundFact
        self.yieldedFactResult = None
        self.isFallback = False
        self.instances = (
            [inst for qn in self.var.fromInstanceQnames for inst in xpCtx.flattenSequence(xpCtx.inScopeVars[qn])]
            if self.var is not None and self.var.fromInstanceQnames
            else [xpCtx.modelXbrl]
        )

    def close(self) -> None:
        self.__dict__.clear()  # dereference

    @property
    def resourceElementName(self) -> str | None:
        if self.isFactVar:
            return _("Fact Variable")
        elif self.isGeneralVar:
            return _("General Variable")
        elif self.isParameter:
            return _("Parameter")
        elif isinstance(self.var, ModelTuple):
            return _("Tuple")
        elif isinstance(self.var, ModelFormula):
            return _("Formula")
        elif isinstance(self.var, ModelValueAssertion):
            return _("ValueAssertion")
        elif isinstance(self.var, ModelExistenceAssertion):
            return _("ExistenceAssertion")
        return None

    def matchesSubPartitions(
            self,
            partition: list[ModelFact],
            aspects: Iterable[AspectKey]
        ) -> Generator[list[ModelFact] | tuple[ModelFact, ...], None, None]:
        if self.var.matches == "true":
            yield partition
            return

        # Variables 4.1
        # If the @matches attribute on the fact variable is omitted or is equal to false then the evaluation result MUST NOT contain any aspect-matched facts.

        # group into aspect-match equivalence classes
        groups: list[list[ModelFact]] = []
        for fact in partition:
            for group in groups:
                if aspectsMatch(self.xpCtx, fact, group[0], aspects):
                    group.append(fact)
                    break
            else:
                groups.append([fact])
        yield from itertools.product(*groups)

    @property
    def evaluationResults(self) -> Generator[Any, None, None]:
        if self.isFactVar:
            if self.isBindAsSequence and self.facts:
                # order aspects to get deterministic handling/performance from run to run
                fPartitions = factsPartitions(self.xpCtx, self.facts, orderAspects(self.aspectsDefined - self.aspectsCovered))
                for factsPartition in fPartitions:
                    for matchesSubPartition in self.matchesSubPartitions(factsPartition, self.aspectsDefined):
                        self.yieldedFact = matchesSubPartition[0]
                        self.yieldedFactContext = self.yieldedFact.context
                        self.yieldedEvaluation = matchesSubPartition
                        self.isFallback = False
                        yield matchesSubPartition
            else:
                for fact in self.facts:
                    self.yieldedFact = fact
                    self.yieldedFactContext = self.yieldedFact.context
                    self.yieldedEvaluation = fact
                    self.isFallback = False
                    yield fact
            if self.values:
                self.yieldedFact = None
                self.yieldedFactContext = None
                self.yieldedEvaluation = "fallback"
                self.isFallback = True
                yield self.values
        elif self.isGeneralVar:
            self.yieldedFact = None
            self.yieldedFactContext = None
            self.isFallback = False

            if self.isBindAsSequence:
                self.yieldedEvaluation = self.values
                yield self.values
            else:
                for value in self.values:
                    self.yieldedEvaluation = value
                    yield value
        elif self.isParameter:
            self.yieldedFact = None
            self.yieldedEvaluation = None
            self.isFallback = False
            yield self.parameterValue

    def matchableBoundFact(self, fbVars: set[QName]) -> Any:  # return from this function has to be hashable
        if (
            self.isFallback
            or self.isParameter
            # remove to allow different gen var evaluations: or self.isGeneralVar
            or self.isGeneralVar
        ):
            return None
        if self.isBindAsSequence:
            return tuple(self.yieldedEvaluation)
        if self.isFormulaResult:
            return self.yieldedFact
        return self.yieldedEvaluation

    def hasDimension(self, dimension: QName) -> bool:
        return dimension in self.definedDimensions(dimension)

    def hasDimensionValueDefined(self, dimension: QName) -> bool:
        return dimension in self.definedDimensions(dimension)

    def definedDimensions(self, dimension: QName) -> set[QName]:
        fact = self.yieldedFact
        if fact.isItem and fact.context is not None:  # type: ignore[union-attr]
            return fact.context.dimAspects(self.xpCtx.defaultDimensionAspects)  # type: ignore[union-attr]
        return set()

    def isDimensionalValid(self, dimension: QName) -> bool:
        return False

    def hasAspectValueUncovered(self, aspect: AspectKey) -> bool:
        if aspect in aspectModelAspect:
            aspect = aspectModelAspect[aspect]  # type: ignore[index]
        return aspect in self.aspectsDefined and aspect not in self.aspectsCovered

    def hasAspectValueCovered(self, aspect: AspectKey) -> bool:
        if aspect in aspectModelAspect:
            aspect = aspectModelAspect[aspect]  # type: ignore[index]
        return aspect in self.aspectsCovered

    def aspectsNotCovered(self, aspects: Iterable[AspectKey]) -> set[AspectKey]:
        return set(a for a in aspects if not self.hasAspectValueCovered(a))

    def hasAspectValueDefined(self, aspect: AspectKey) -> bool:
        if aspect in aspectModelAspect:
            aspect = aspectModelAspect[aspect]  # type: ignore[index]
        return aspect in self.aspectsDefined

    def aspectValue(self, aspect: AspectKey) -> Any:
        fact = self.yieldedFact
        if fact is None:
            if aspect == Aspect.DIMENSIONS:
                return set()
            else:
                return None
        if aspect == Aspect.LOCATION:
            return fact.getparent()
        elif aspect == Aspect.LOCATION_RULE:
            return fact
        elif aspect == Aspect.CONCEPT:
            return fact.qname
        elif fact.isTuple or fact.context is None:
            return None  # subsequent aspects don't exist for tuples
        # context is known to be not None after here
        elif aspect == Aspect.PERIOD:
            return fact.context.period
        elif aspect == Aspect.PERIOD_TYPE:
            if fact.context.isInstantPeriod:
                return "instant"
            elif fact.context.isStartEndPeriod:
                return "duration"
            elif fact.context.isForeverPeriod:
                return "forever"
            return None
        elif aspect == Aspect.INSTANT:
            return fact.context.instantDatetime
        elif aspect == Aspect.START:
            return fact.context.startDatetime
        elif aspect == Aspect.END:
            return fact.context.endDatetime
        elif aspect == Aspect.ENTITY_IDENTIFIER:
            return fact.context.entityIdentifierElement
        elif aspect == Aspect.SCHEME:
            return fact.context.entityIdentifier[0]
        elif aspect == Aspect.VALUE:
            return fact.context.entityIdentifier[1]
        elif aspect in (
            Aspect.COMPLETE_SEGMENT,
            Aspect.COMPLETE_SCENARIO,
            Aspect.NON_XDT_SEGMENT,
            Aspect.NON_XDT_SCENARIO,
        ):
            return fact.context.nonDimValues(cast(int, aspect))
        elif aspect == Aspect.DIMENSIONS:
            return fact.context.dimAspects(self.xpCtx.defaultDimensionAspects)
        elif isinstance(aspect, QName):
            return fact.context.dimValue(aspect)
        elif fact.unit is not None:
            if aspect == Aspect.UNIT:
                return fact.unit
            elif aspect in (Aspect.UNIT_MEASURES, Aspect.MULTIPLY_BY, Aspect.DIVIDE_BY):
                return fact.unit.measures
        return None
