import re
from types import SimpleNamespace

import pytest
from lxml import etree

from arelle.ModelValue import qname
from arelle.plugin.cdrFormula.cdrParser import parse
from arelle.plugin.cdrFormula.cdrXbrlFormula import (
    ConceptKinds,
    NotTranslatable,
    _offsetDateExpr,
    _Translator,
    formulaLinkbase,
)

CC = "https://www.cdr.ffiec.gov/xbrl/call/concepts"
XBRLI = "http://www.xbrl.org/2003/instance"
VA = "http://xbrl.org/2008/assertion/value"
VARIABLE = "http://xbrl.org/2008/variable"
XLINK = "http://www.w3.org/1999/xlink"


def concept(name: str, typeName: str = "monetaryItemType", baseXsdType: str = "decimal"):
    """Just the attributes of a ModelConcept that ConceptKinds reads."""
    return SimpleNamespace(name=name, isItem=True, qname=qname(CC, f"cc:{name}"),
                           typeQname=qname(XBRLI, f"xbrli:{typeName}"), baseXsdType=baseXsdType)


CONCEPTS = [concept("RCON2170"), concept("RCFD2170"), concept("RCON3210"), concept("RCON2948"),
            concept("RCON9999", "dateItemType", "date"), concept("RCONB544", "stringItemType", "string"),
            concept("RCONFT06", "booleanItemType", "boolean")]


def translate(source: str, concepts=CONCEPTS) -> str:
    return _Translator(ConceptKinds(concepts)).translate(parse(source))


def linkbase(edits: dict[str, str], concepts=CONCEPTS):
    doc, skipped = formulaLinkbase([(name, parse(src)) for name, src in edits.items()], concepts)
    return etree.fromstring(doc.encode("utf-8")), skipped


def arcsFrom(root, label: str, arcName: str = "variableArc") -> list[str]:
    return [a.get("name") for a in root.iter(f"{{{VARIABLE}}}{arcName}") if a.get(f"{{{XLINK}}}from") == label]


class TestTranslator:
    def test_concept_names_are_case_insensitive(self):
        assert translate("cc:rcon2170[P0]") == "xs:decimal($RCON2170_P0)"

    def test_fact_kinds(self):
        assert translate("cc:RCONB544[P0]") == "data($RCONB544_P0)"
        assert translate("cc:RCONFT06[P0]") == "xs:boolean($RCONFT06_P0)"

    def test_concept_not_in_dts_is_empty(self):
        assert translate("cc:RCONZZZZ[P0]") == "()"

    def test_period_offset_names_the_variable(self):
        assert translate("cc:RCON2170[-P1Y/-06-end]") == "xs:decimal($RCON2170__P1Y__06_end)"

    def test_and_chain_is_flat(self):
        # Arelle's XPath parser recurses once per nesting level, so long chains must not nest
        xp = translate(" And ".join(f"cc:RCON2170[-P{i}Q] >= 0" for i in range(1, 8)))
        assert xp.count("for ") == 1 and xp.count(" and ") == 6

    def test_arithmetic_chain_is_flat(self):
        xp = translate("cc:RCON2170[P0] - cc:RCON3210[P0] - cc:RCON2948[P0] + cc:RCFD2170[P0]")
        assert xp == "(xs:decimal($RCON2170_P0) - xs:decimal($RCON3210_P0) - xs:decimal($RCON2948_P0) + xs:decimal($RCFD2170_P0))"

    def test_arithmetic_keeps_needed_parentheses(self):
        xp = translate("cc:RCON2170[P0] - (cc:RCON3210[P0] + cc:RCON2948[P0])")
        assert xp == "(xs:decimal($RCON2170_P0) - (xs:decimal($RCON3210_P0) + xs:decimal($RCON2948_P0)))"

    def test_logical_operators_lift_empty_operands(self):
        # "for" over an empty operand gives an empty result, as NULL does in the interpreter
        assert translate("Not(cc:RCONFT06[P0])") == "(for $t1 in xs:boolean($RCONFT06_P0) return not($t1))"
        assert translate("If(cc:RCONFT06[P0], 1, 2)") == "(for $t1 in xs:boolean($RCONFT06_P0) return (if ($t1) then 1 else 2))"

    def test_division_by_zero_is_empty(self):
        assert translate("cc:RCON2170[P0] / cc:RCON3210[P0]") == \
            "(for $t1 in xs:decimal($RCON3210_P0) return (if ($t1 eq 0) then () else (xs:decimal($RCON2170_P0) div $t1)))"

    def test_existing_of_takes_the_first_value(self):
        assert translate("ExistingOf(cc:RCON2170[P0], 0)") == "(xs:decimal($RCON2170_P0), 0)[1]"

    def test_report_date(self):
        assert translate("MonthOf(Context.Period.EndDate) = 12") == \
            "((for $t1 in $cdr:reportDate return month-from-date(xs:date($t1))) eq 12)"

    @pytest.mark.parametrize("source", [
        "PCTOF(cc:RCON2170[P0], cc:RCON3210[P0])",   # UBPR function
        "CHANGEYI(#cc:RCON2170, 1)",                 # concept reference
        "IsNil(cc:RCON2170[P0])",
        "Round(cc:RCON2170[P0], cc:RCON3210[P0])",   # digits not a literal
        "Some.Other.Name = 1",
    ])
    def test_not_translatable(self, source):
        with pytest.raises(NotTranslatable):
            translate(source)

    def test_unsupported_offset(self):
        with pytest.raises(NotTranslatable):
            _offsetDateExpr("-P1D")


class TestLinkbase:
    def test_one_value_assertion_per_edit(self):
        root, skipped = linkbase({"R0130.2035": "cc:RCON2170[P0] >= 0", "Neg.RCA": "cc:RCON3210[-P1Q] >= 0"})
        assertions = list(root.iter(f"{{{VA}}}valueAssertion"))
        assert [a.get("id") for a in assertions] == ["R0130.2035", "Neg.RCA"]
        assert all(a.get("implicitFiltering") == "true" and a.get("test") == "$result" for a in assertions)
        assert skipped == {}

    def test_ids_that_cannot_start_an_xml_id_are_prefixed(self):
        root, _ = linkbase({"031": "cc:RCON2170[P0] >= 0"})
        assert next(root.iter(f"{{{VA}}}valueAssertion")).get("id") == "_031"

    def test_untranslatable_edits_are_skipped_with_reason(self):
        root, skipped = linkbase({"R1": "cc:RCON2170[P0] >= 0", "U1": "IsNil(cc:RCON2170[P0])"})
        assert list(skipped) == ["U1"] and "isnil" in skipped["U1"]
        assert len(list(root.iter(f"{{{VA}}}valueAssertion"))) == 1

    def test_fact_variables_fall_back_to_empty_and_are_shared(self):
        root, _ = linkbase({"R1": "cc:RCON2170[P0] >= 0", "R2": "cc:RCON2170[P0] > cc:RCON2170[-P1Q]"})
        factVars = {v.get(f"{{{XLINK}}}label"): v for v in root.iter(f"{{{VARIABLE}}}factVariable")}
        assert set(factVars) == {"v_anchor", "v_RCON2170_P0", "v_RCON2170__P1Q"}
        assert all(v.get("fallbackValue") == "()" for k, v in factVars.items() if k != "v_anchor")
        assert arcsFrom(root, "a1") == ["result", "anchor", "RCON2170_P0", "RCON2170__P1Q"]

    def test_each_period_offset_has_a_parameter_and_period_filter(self):
        root, _ = linkbase({"R1": "cc:RCON2170[P0] > cc:RCON2170[-P1Y/-12-end]"})
        params = {p.get("name") for p in root.iter(f"{{{VARIABLE}}}parameter")}
        assert params == {"cdr:reportDate", "cdr:end_P0", "cdr:end__P1Y__12_end"}

    def test_anchor_binds_total_assets_at_the_report_date(self):
        root, _ = linkbase({"R0002.7523": "ExistsNonEmpty(cc:RCONB544[P0])"})
        anchor = next(v for v in root.iter(f"{{{VARIABLE}}}factVariable") if v.get(f"{{{XLINK}}}label") == "v_anchor")
        assert anchor.get("bindAsSequence") == "true" and anchor.get("fallbackValue") is None
        filters = [a.get(f"{{{XLINK}}}to") for a in root.iter(f"{{{VARIABLE}}}variableFilterArc")
                   if a.get(f"{{{XLINK}}}from") == "v_anchor"]
        assert filters == ["cf_anchor", "pf_P0", "acf_unit"]
        cfAnchor = etree.tostring(next(e for e in root.iter() if e.get(f"{{{XLINK}}}label") == "cf_anchor")).decode()
        assert re.findall(r":(RC\w+)</cf:qname>", cfAnchor) == ["RCON2170", "RCFD2170"]
        assert arcsFrom(root, "a0") == ["result", "anchor", "RCONB544_P0"]

    def test_no_anchor_without_total_assets(self):
        root, _ = linkbase({"R1": "cc:RCON3210[P0] >= 0"}, [c for c in CONCEPTS if not c.name.endswith("2170")])
        assert "anchor" not in arcsFrom(root, "a0")
        assert all(v.get(f"{{{XLINK}}}label") != "v_anchor" for v in root.iter(f"{{{VARIABLE}}}factVariable"))
