from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from arelle.ModelFormulaObject import ModelFactVariable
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
