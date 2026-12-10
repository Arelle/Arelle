from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

import arelle.ModelFormulaObject  # noqa: F401  # load before FormulaEvaluator to avoid a circular import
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


def test_bind_variables_restores_bindings_after_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    def raisingEvaluateVar(*args: Any) -> None:
        raise XPathContext.XPathException(None, "err:XPTY0004", "error")

    monkeypatch.setattr(FormulaEvaluator, "VariableBinding", _VariableBinding)
    monkeypatch.setattr(FormulaEvaluator, "evaluateVar", raisingEvaluateVar)
    priorBinding = object()
    xpCtx = SimpleNamespace(
        inScopeVars={VAR_QNAME: "parameter"},
        varBindings={VAR_QNAME: priorBinding},
        formulaOptions=SimpleNamespace(traceVariableFiltersResult=False),
        isRunTimeExceeded=False,
        isVariableSetRunTimeExceeded=False,
    )
    varSet = SimpleNamespace(orderedVariableRelationships=[SimpleNamespace(variableQname=VAR_QNAME)])

    with pytest.raises(XPathContext.XPathException):
        FormulaEvaluator.bindVariables(xpCtx, varSet, 0, {}, {})  # type: ignore[arg-type]

    assert xpCtx.inScopeVars == {VAR_QNAME: "parameter"}
    assert xpCtx.varBindings == {VAR_QNAME: priorBinding}
