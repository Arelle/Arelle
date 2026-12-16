from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from arelle.ModelFormulaObject import FormulaOptions, ModelFactVariable, ModelFormula
from arelle.formula import FormulaEvaluator, XPathContext
from arelle.ModelValue import qname

VAR_QNAME = qname("v", noPrefixIsNoNamespace=True)


class _VariableBinding:
    def __init__(self, xpCtx: Any, varRel: Any) -> None:
        self.var = None
        self.isFactVar = False
        self.isGeneralVar = False
        self.isParameter = False
        self.evaluationResults = ["bound"]

    def close(self) -> None:
        pass


@pytest.mark.parametrize(
    "priorVars, removeBindings",
    [
        pytest.param({}, False, id="unbound"),
        pytest.param({VAR_QNAME: None}, False, id="empty-sequence"),
        pytest.param({VAR_QNAME: "parameter"}, False, id="parameter"),
        pytest.param({}, True, id="already-removed"),
    ],
)
def test_bind_variables_restores_bindings_after_exception(
    monkeypatch: pytest.MonkeyPatch,
    priorVars: dict[Any, Any],
    removeBindings: bool,
) -> None:
    def raisingEvaluateVar(*args: Any) -> None:
        if removeBindings:
            del xpCtx.inScopeVars[VAR_QNAME]
            del xpCtx.varBindings[VAR_QNAME]
        raise XPathContext.XPathException(None, "err:XPTY0004", "error")

    monkeypatch.setattr(FormulaEvaluator, "VariableBinding", _VariableBinding)
    monkeypatch.setattr(FormulaEvaluator, "evaluateVar", raisingEvaluateVar)
    priorBindings = {VAR_QNAME: object()} if VAR_QNAME in priorVars else {}
    xpCtx = SimpleNamespace(
        inScopeVars=priorVars.copy(),
        varBindings=priorBindings.copy(),
        formulaOptions=SimpleNamespace(traceVariableFiltersResult=False),
        isRunTimeExceeded=False,
        isVariableSetRunTimeExceeded=False,
    )
    varSet = SimpleNamespace(orderedVariableRelationships=[SimpleNamespace(variableQname=VAR_QNAME)])

    with pytest.raises(XPathContext.XPathException):
        FormulaEvaluator.bindVariables(xpCtx, varSet, 0, {}, {})  # type: ignore[arg-type]

    assert xpCtx.inScopeVars == priorVars
    assert xpCtx.varBindings == priorBindings


@pytest.fixture
def variable_scope(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock, Mock]:
    formula = Mock(
        spec=ModelFormula,
        evaluationNumber=0,
        preconditions=[],
        valueProg=[],
        outputInstanceQname=None,
        hasConsistencyAssertion=False,
    )
    dependent = SimpleNamespace(fromInstanceQnames=None)
    relationship = SimpleNamespace(variableQname=VAR_QNAME, toModelObject=dependent)
    xpCtx = Mock(
        inScopeVars={},
        varBindings={},
        evaluations=[],
        evaluationHashDicts={},
        formulaOptions=FormulaOptions(),
        isRunTimeExceeded=False,
    )
    xpCtx.evaluate.return_value = [123]
    xpCtx.modelXbrl.relationshipSet.return_value.fromModelObject.return_value = [relationship]
    evaluate = Mock()
    monkeypatch.setattr(FormulaEvaluator, "evaluate", evaluate)
    return xpCtx, formula, evaluate


@pytest.mark.parametrize(
    "priorVars",
    [
        pytest.param({}, id="unbound"),
        pytest.param({VAR_QNAME: None}, id="empty-sequence"),
        pytest.param({VAR_QNAME: "parameter"}, id="parameter"),
    ],
)
def test_variable_scope_restores_bindings(
    variable_scope: tuple[Mock, Mock, Mock],
    priorVars: dict[Any, Any],
) -> None:
    xpCtx, formula, evaluate = variable_scope
    priorBindings = {VAR_QNAME: Mock(isFactVar=False, isFallback=False)} if VAR_QNAME in priorVars else {}
    xpCtx.inScopeVars = priorVars.copy()
    xpCtx.varBindings = priorBindings.copy()

    def evaluateDependent(*args: Any) -> None:
        assert xpCtx.inScopeVars[VAR_QNAME] == [123]
        assert xpCtx.varBindings[VAR_QNAME].yieldedEvaluation == [123]

    evaluate.side_effect = evaluateDependent
    FormulaEvaluator.evaluateVariableBindings(xpCtx, formula, {})

    evaluate.assert_called_once()
    assert xpCtx.inScopeVars == priorVars
    assert xpCtx.varBindings == priorBindings


def test_variable_scope_handles_already_removed_bindings(variable_scope: tuple[Mock, Mock, Mock]) -> None:
    xpCtx, formula, evaluate = variable_scope

    def removeBindings(*args: Any) -> None:
        del xpCtx.inScopeVars[VAR_QNAME]
        del xpCtx.varBindings[VAR_QNAME]

    evaluate.side_effect = removeBindings
    FormulaEvaluator.evaluateVariableBindings(xpCtx, formula, {})

    evaluate.assert_called_once()
    assert xpCtx.inScopeVars == {}
    assert xpCtx.varBindings == {}


def test_variable_scope_restores_bindings_after_exception(variable_scope: tuple[Mock, Mock, Mock]) -> None:
    xpCtx, formula, evaluate = variable_scope
    priorBinding = Mock(isFactVar=False, isFallback=False)
    xpCtx.inScopeVars[VAR_QNAME] = "parameter"
    xpCtx.varBindings[VAR_QNAME] = priorBinding
    evaluate.side_effect = XPathContext.XPathException(None, "err:XPTY0004", "error")

    FormulaEvaluator.evaluateVariableBindings(xpCtx, formula, {})

    evaluate.assert_called_once()
    assert xpCtx.inScopeVars == {VAR_QNAME: "parameter"}
    assert xpCtx.varBindings == {VAR_QNAME: priorBinding}


def _bind_fact_variable(facts: set[object], *, hasIndependentVariable: bool = False) -> SimpleNamespace:
    variable = Mock(spec=ModelFactVariable, hasNoVariableDependencies=True, fallbackValueProg=[0], nils="false")
    dependent = Mock(spec=ModelFactVariable)
    dependent.variableRefs.return_value = {VAR_QNAME}
    relationships = [
        SimpleNamespace(variableQname=VAR_QNAME, toModelObject=variable),
        SimpleNamespace(variableQname=qname("dependent"), toModelObject=dependent),
    ]
    if hasIndependentVariable:
        independent = Mock(spec=ModelFactVariable)
        independent.variableRefs.return_value = set()
        relationships.append(SimpleNamespace(variableQname=qname("independent"), toModelObject=independent))
    varSet = SimpleNamespace(
        aspectModel="dimensional", implicitFiltering="true", orderedVariableRelationships=relationships
    )
    xpCtx = SimpleNamespace(
        varBindings={},
        evaluate=Mock(return_value=[0]),
        formulaOptions=SimpleNamespace(
            traceVariableFilterWinnowing=False, traceVariableFiltersResult=False, traceVariableExpressionResult=False
        ),
    )
    binding = SimpleNamespace(var=variable)
    cachedFacts = {VAR_QNAME: (facts, set(), set())}
    FormulaEvaluator.bindFactVariable(xpCtx, varSet, cachedFacts, {}, VAR_QNAME, binding)  # type: ignore[arg-type]
    return binding


def test_matching_fact_skips_redundant_fallback() -> None:
    binding = _bind_fact_variable(facts={object()})
    assert binding.values is None


def test_missing_fact_uses_fallback() -> None:
    binding = _bind_fact_variable(facts=set())
    assert binding.values == [0]


def test_independent_fact_variable_preserves_fallback() -> None:
    binding = _bind_fact_variable(facts={object()}, hasIndependentVariable=True)
    assert binding.values == [0]
