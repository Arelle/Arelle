"""
See COPYRIGHT.md for copyright information.
"""
from __future__ import annotations

from collections.abc import Callable

import pytest

from arelle import FunctionIxt
from arelle.formula.XPathContext import FunctionArgType

DECIMAL_TRANSFORMS = [
    (FunctionIxt.numdotdecimalTR4, ",", "."),
    (FunctionIxt.numcommadecimalTR4, ".", ","),
    (FunctionIxt.numdotdecimalApos, "'", "."),
    (FunctionIxt.numcommadecimalApos, "’", ","),
]


@pytest.mark.parametrize("transform,grouping,decimal", DECIMAL_TRANSFORMS)
@pytest.mark.parametrize("template,expected", [
    pytest.param(" 01{grouping}234 567 {decimal} 8\u00a090  ", "1234567.89", id="mixed-spaces"),
    pytest.param(" {decimal} 50 ", "0.5", id="no-integer-part"),
    pytest.param("1{decimal} ", "1", id="space-after-decimal"),
    pytest.param(" 1 234 ", "1234", id="space-grouping"),
])
def test_decimal_valid(
    transform: Callable[[str], str], grouping: str, decimal: str, template: str, expected: str,
) -> None:
    value = template.format(grouping=grouping, decimal=decimal)
    assert transform(value) == expected


@pytest.mark.parametrize("transform,grouping,decimal", DECIMAL_TRANSFORMS)
@pytest.mark.parametrize("template", [
    pytest.param("1{decimal}", id="bare-decimal-separator"),
    pytest.param("1{decimal}2{grouping}3", id="grouping-in-fraction"),
    pytest.param("1\t234", id="internal-tab"),
    pytest.param(" 1 234 USD", id="currency-suffix"),
])
def test_decimal_invalid(transform: Callable[[str], str], grouping: str, decimal: str, template: str) -> None:
    value = template.format(grouping=grouping, decimal=decimal)
    with pytest.raises(FunctionArgType):
        transform(value)
