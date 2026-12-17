from __future__ import annotations

from pathlib import Path

import pytest

from arelle.api.Session import Session
from arelle.RuntimeOptions import RuntimeOptions

_TAXONOMY = """<?xml version="1.0" encoding="UTF-8"?>
<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"
           xmlns:xbrli="http://www.xbrl.org/2003/instance"
           xmlns:link="http://www.xbrl.org/2003/linkbase"
           xmlns:xlink="http://www.w3.org/1999/xlink"
           targetNamespace="http://example.com/eg"
           elementFormDefault="qualified">
  <xs:annotation>
    <xs:appinfo>
      <link:linkbaseRef xlink:type="simple" xlink:href="formula.xml"
                        xlink:arcrole="http://www.w3.org/1999/xlink/properties/linkbase"/>
    </xs:appinfo>
  </xs:annotation>
  <xs:import namespace="http://www.xbrl.org/2003/instance"
             schemaLocation="http://www.xbrl.org/2003/xbrl-instance-2003-12-31.xsd"/>
  <xs:element name="Item" id="eg_Item" type="xbrli:stringItemType"
              substitutionGroup="xbrli:item" xbrli:periodType="duration"/>
</xs:schema>
"""

# An existence assertion with no fact to find: unsatisfied whenever it runs.
_FORMULA = """<?xml version="1.0" encoding="UTF-8"?>
<link:linkbase xmlns:link="http://www.xbrl.org/2003/linkbase"
               xmlns:xlink="http://www.w3.org/1999/xlink"
               xmlns:generic="http://xbrl.org/2008/generic"
               xmlns:ea="http://xbrl.org/2008/assertion/existence"
               xmlns:variable="http://xbrl.org/2008/variable"
               xmlns:cf="http://xbrl.org/2008/filter/concept"
               xmlns:eg="http://example.com/eg"
               xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
               xsi:schemaLocation="http://www.xbrl.org/2003/linkbase http://www.xbrl.org/2003/xbrl-linkbase-2003-12-31.xsd
                 http://xbrl.org/2008/generic http://www.xbrl.org/2008/generic-link.xsd
                 http://xbrl.org/2008/assertion/existence http://www.xbrl.org/2008/existence-assertion.xsd
                 http://xbrl.org/2008/variable http://www.xbrl.org/2008/variable.xsd
                 http://xbrl.org/2008/filter/concept http://www.xbrl.org/2008/concept-filter.xsd">
  <link:roleRef roleURI="http://www.xbrl.org/2008/role/link"
                xlink:type="simple" xlink:href="http://www.xbrl.org/2008/generic-link.xsd#standard-link-role"/>
  <link:arcroleRef arcroleURI="http://xbrl.org/arcrole/2008/variable-set"
                   xlink:type="simple" xlink:href="http://www.xbrl.org/2008/variable.xsd#variable-set"/>
  <link:arcroleRef arcroleURI="http://xbrl.org/arcrole/2008/variable-filter"
                   xlink:type="simple" xlink:href="http://www.xbrl.org/2008/variable.xsd#variable-filter"/>
  <generic:link xlink:type="extended" xlink:role="http://www.xbrl.org/2008/role/link">
    <ea:existenceAssertion xlink:type="resource" xlink:label="assertion" id="itemExists"
                           aspectModel="dimensional" implicitFiltering="true"/>
    <variable:factVariable xlink:type="resource" xlink:label="item" bindAsSequence="false"/>
    <cf:conceptName xlink:type="resource" xlink:label="itemConcept">
      <cf:concept><cf:qname>eg:Item</cf:qname></cf:concept>
    </cf:conceptName>
    <variable:variableArc xlink:type="arc" xlink:arcrole="http://xbrl.org/arcrole/2008/variable-set"
                          xlink:from="assertion" xlink:to="item" name="item"/>
    <variable:variableFilterArc xlink:type="arc" xlink:arcrole="http://xbrl.org/arcrole/2008/variable-filter"
                                xlink:from="item" xlink:to="itemConcept" complement="false" cover="true"/>
  </generic:link>
</link:linkbase>
"""

# The same assertion with a test that does not compile.
_BROKEN_FORMULA = _FORMULA.replace('implicitFiltering="true"/>', 'implicitFiltering="true" test="1 +"/>')

_INSTANCE = """<?xml version="1.0" encoding="UTF-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
            xmlns:link="http://www.xbrl.org/2003/linkbase"
            xmlns:xlink="http://www.w3.org/1999/xlink">
  <link:schemaRef xlink:type="simple" xlink:href="taxonomy.xsd"/>
</xbrli:xbrl>
"""

# The same empty report as xBRL-JSON and as xBRL-CSV.
_JSON_REPORT = """{
  "documentInfo": {
    "documentType": "https://xbrl.org/2021/xbrl-json",
    "namespaces": {"eg": "http://example.com/eg"},
    "taxonomy": ["taxonomy.xsd"]
  },
  "facts": {}
}
"""

_CSV_REPORT = """{
  "documentInfo": {
    "documentType": "https://xbrl.org/2021/xbrl-csv",
    "namespaces": {"eg": "http://example.com/eg"},
    "taxonomy": ["taxonomy.xsd"]
  },
  "tableTemplates": {
    "t": {
      "dimensions": {"entity": "eg:1", "period": "2024-01-01..2024-12-31"},
      "columns": {"value": {"dimensions": {"concept": "eg:Item"}}}
    }
  },
  "tables": {"t": {"url": "t.csv"}}
}
"""


def _assertionResults(
    tmp_path: Path, entrypoint: str, formulaAction: str | None, formula: str = _FORMULA
) -> str:
    (tmp_path / "taxonomy.xsd").write_text(_TAXONOMY, encoding="utf-8")
    (tmp_path / "formula.xml").write_text(formula, encoding="utf-8")
    (tmp_path / "instance.xml").write_text(_INSTANCE, encoding="utf-8")
    (tmp_path / "report.json").write_text(_JSON_REPORT, encoding="utf-8")
    (tmp_path / "report-csv.json").write_text(_CSV_REPORT, encoding="utf-8")
    (tmp_path / "t.csv").write_text("value\n", encoding="utf-8")
    with Session() as session:
        session.run(
            RuntimeOptions(
                entrypointFile=str(tmp_path / entrypoint),
                workOffline=True,
                logFile="logToBuffer",
                logFormat="[%(messageCode)s] %(message)s",
                validate=True,
                formulaAction=formulaAction,
                formulaAsserResultCounts=True,
            )
        )
        return session.get_logs("text")


@pytest.mark.parametrize("formulaAction", [None, "validate"])
def test_formulas_are_compiled_not_run_on_a_dts(tmp_path: Path, formulaAction: str | None) -> None:
    logs = _assertionResults(tmp_path, "taxonomy.xsd", formulaAction)
    assert "itemExists" not in logs
    assert "error" not in logs.lower()


@pytest.mark.parametrize("formulaAction", [None, "validate"])
def test_formulas_that_do_not_compile_are_reported_on_a_dts(
    tmp_path: Path, formulaAction: str | None
) -> None:
    logs = _assertionResults(tmp_path, "taxonomy.xsd", formulaAction, _BROKEN_FORMULA)
    assert "[err:XPST0003]" in logs
    assert "evaluations" not in logs


def test_formulas_run_on_a_dts_when_asked(tmp_path: Path) -> None:
    logs = _assertionResults(tmp_path, "taxonomy.xsd", "run")
    assert "Existence Assertion itemExists evaluations : 0 satisfied, 1 not satisfied" in logs


@pytest.mark.parametrize("report", ["instance.xml", "report.json", "report-csv.json"])
@pytest.mark.parametrize("formulaAction", [None, "run"])
def test_formulas_run_on_a_report(tmp_path: Path, formulaAction: str | None, report: str) -> None:
    logs = _assertionResults(tmp_path, report, formulaAction)
    assert "Existence Assertion itemExists evaluations : 0 satisfied, 1 not satisfied" in logs
