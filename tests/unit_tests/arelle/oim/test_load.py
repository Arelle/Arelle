from __future__ import annotations

import io
import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from arelle import ModelRelationshipSet, ModelXbrl
from arelle.api.Session import Session
from arelle.FileSource import FileSource
from arelle.ModelDtsObject import ModelRelationship
from arelle.oim.Load import (
    CSV_FACTS_FILE,
    NONE_CELL,
    OIMException,
    getTaxonomyContextElement,
    openCsvReader,
    parseParameterValues,
)
from arelle.RuntimeOptions import RuntimeOptions


def _mock_model_xbrl(dts_context_elements: list[str]) -> Mock:
    return Mock(
        spec=ModelXbrl,
        relationshipSet=lambda x: Mock(
            spec=ModelRelationshipSet,
            modelRelationships=[
                Mock(spec_set=ModelRelationship, contextElement=context_element)
                for context_element in dts_context_elements
            ]
        )
    )


class TestLoadFromOIM:

    @pytest.mark.parametrize(
        "value, expected",
        [
            ("", ""),
            ("value", "value"),
            ("#empty", ""),
            ("#nil", None),
            ("#none", NONE_CELL),
            ("##escaped", "#escaped"),
        ],
    )
    def test_parse_parameter_values(self, value: str, expected: str | None) -> None:
        parameters = {"parameter": value}
        error = Mock()

        parseParameterValues(parameters, error)

        if expected is NONE_CELL:
            assert parameters["parameter"] is NONE_CELL
        else:
            assert parameters["parameter"] == expected
        error.assert_not_called()

    def test_parse_parameter_values_unknown_special_value(self) -> None:
        parameters = {"parameter": "#unknown"}
        error = Mock()

        parseParameterValues(parameters, error)

        assert parameters["parameter"] == "#unknown"
        error.assert_called_once()
        assert error.call_args.args[0] == "xbrlce:unknownSpecialValue"

    @pytest.mark.parametrize(
        "dts_context_elements, expected_context_element",
        [
            ([], "scenario"),
            (["scenario"], "scenario"),
            (["segment"], "segment"),
            (["segment", "scenario"], "scenario"),
        ]
    )
    def test_get_taxonomy_context_element(self, dts_context_elements: list[str], expected_context_element: str) -> None:
        model_xbrl = _mock_model_xbrl(dts_context_elements)

        result = getTaxonomyContextElement(model_xbrl)

        assert result == expected_context_element


def _stream_file_source(data: bytes, streams: list[io.BytesIO]) -> Mock:
    def stream(filepath: str) -> io.BytesIO:
        handle = io.BytesIO(data)
        streams.append(handle)
        return handle

    return Mock(spec=FileSource, stream=stream)


def test_open_csv_reader_opens_the_file_once_and_closes_it() -> None:
    streams: list[io.BytesIO] = []
    file_source = _stream_file_source(b"a,b\n1,2\n", streams)
    assert list(openCsvReader(file_source, "t.csv", CSV_FACTS_FILE)) == [
        ["a", "b"],
        ["1", "2"],
    ]
    (stream,) = streams
    assert stream.closed


def test_open_csv_reader_closes_the_file_when_a_check_fails() -> None:
    streams: list[io.BytesIO] = []
    file_source = _stream_file_source("a,b\n".encode("utf-16"), streams)
    with pytest.raises(OIMException):
        openCsvReader(file_source, "t.csv", CSV_FACTS_FILE)
    (stream,) = streams
    assert stream.closed


def test_open_csv_reader_keeps_line_breaks_inside_quoted_cells() -> None:
    file_source = _stream_file_source(b'a,b\r\n"x\r\ny",2\r\n', [])
    assert list(openCsvReader(file_source, "t.csv", CSV_FACTS_FILE)) == [["a", "b"], ["x\r\ny", "2"]]


def _write_oim_report(tmp_path: Path, report_format: str, namespaces: dict[str, str]) -> Path:
    (tmp_path / "taxonomy.xsd").write_text(
        '<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema" targetNamespace="https://example.com/taxonomy"/>',
        encoding="utf-8",
    )
    report = {
        "documentInfo": {
            "documentType": f"https://xbrl.org/2021/xbrl-{report_format}",
            "namespaces": namespaces,
            "taxonomy": ["taxonomy.xsd"],
        },
    }
    if report_format == "json":
        report["facts"] = {}
    report_path = tmp_path / "report.json"
    report_path.write_text(json.dumps(report), encoding="utf-8")
    return report_path


def _load_oim_errors(report_path: Path) -> list[str]:
    with Session() as session:
        session.run(RuntimeOptions(
            entrypointFile=str(report_path),
            workOffline=True,
            keepOpen=True,
            validate=True,
            disablePersistentConfig=True,
        ))
        (model,) = session.get_models()
        assert model.modelDocument is not None
        return model.errors.copy()


def test_non_reserved_namespace_aliases(tmp_path: Path) -> None:
    namespaces = {
        "enumeration": "http://xbrl.org/2020/extensible-enumerations-2.0",
        "csvErrors": "https://xbrl.org/2021/xbrl-csv/error",
        "enum2": "https://example.com/enumeration",
        "xbrlce": "https://example.com/errors",
    }
    assert _load_oim_errors(_write_oim_report(tmp_path, "csv", namespaces)) == []
