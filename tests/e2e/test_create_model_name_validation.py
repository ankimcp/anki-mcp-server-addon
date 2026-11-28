"""Tests for create_model's name rules.

Anki silently changes some names when it saves a note type (removes ':' from
a field name, strips a leading '#', appends '+' to a case-insensitive
duplicate, removes '"' from the note type name). create_model refuses such
names up front, creating nothing, and reports the names Anki stored.

Assertions use substrings of our own messages and hints, never Anki's
localized wording. Note types cannot be deleted through the MCP surface, so
every model here is uniquely named and simply left in the container.
"""
from __future__ import annotations

import pytest

from .conftest import unique_id
from .helpers import call_tool

STRASSE_LOWER = "Stra\N{LATIN SMALL LETTER SHARP S}e"
CAFE = "Caf\N{LATIN SMALL LETTER E WITH ACUTE}"
OMEGA = "\N{GREEK CAPITAL LETTER OMEGA}mega"

CARD_TEMPLATES = [
    {
        "Name": "Card 1",
        "Front": "{{Front}}",
        "Back": "{{FrontSide}}<hr id=answer>{{Back}}",
    },
]


def _model_names() -> list[str]:
    result = call_tool("model_names")
    assert result.get("isError") is not True, f"model_names failed: {result}"
    return result["modelNames"]


def _error_text(result: dict) -> str:
    assert result.get("isError") is True, f"expected an error: {result}"
    return " ".join(part.get("text", "") for part in result.get("content", []))


def _create(model_name: str, fields: list[str], templates: list[dict] = CARD_TEMPLATES) -> dict:
    return call_tool("create_model", {
        "model_name": model_name,
        "in_order_fields": fields,
        "card_templates": templates,
    })


class TestCreateModelNameValidation:
    def test_field_name_with_colon_rejected(self):
        model_name = f"NameColon{unique_id()}"
        text = _error_text(_create(model_name, ["Front", "Back", "A:B"]))

        assert 'Field name "A:B" contains \':\'' in text, text
        assert 'would store "AB" instead. Use "AB"' in text, text
        assert model_name not in _model_names()

    def test_field_name_with_leading_hash_rejected(self):
        model_name = f"NameHash{unique_id()}"
        text = _error_text(_create(model_name, ["Front", "Back", "#Lead"]))

        assert "Field name \"#Lead\" starts with '#'" in text, text
        assert 'would store "Lead" instead' in text, text
        assert model_name not in _model_names()

    @pytest.mark.parametrize(
        "field_name,problem,suggested",
        [
            ("Br{ace", "contains '{'", "Brace"),
            ("Br}ace", "contains '}'", "Brace"),
            ("/Lead", "starts with '/'", "Lead"),
            ("^Lead", "starts with '^'", "Lead"),
        ],
    )
    def test_brace_and_leading_slash_or_caret_rejected(self, field_name, problem, suggested):
        model_name = f"NameChars{unique_id()}"
        text = _error_text(_create(model_name, ["Front", "Back", field_name]))

        assert f'Field name "{field_name}" {problem}' in text, text
        assert f'would store "{suggested}" instead' in text, text
        assert model_name not in _model_names()

    def test_non_ascii_case_insensitive_field_collision_rejected(self):
        model_name = f"NameSharpS{unique_id()}"
        text = _error_text(_create(model_name, ["Front", "Back", STRASSE_LOWER, "STRASSE"]))

        assert 'Field names "' + STRASSE_LOWER + '" and "STRASSE" collide' in text, text
        assert model_name not in _model_names()

    def test_tricky_but_legal_names_stored_unchanged(self):
        model_name = f"NameLegal{unique_id()}"
        fields = ["Front", "Back", "Trail#", "Two Words", CAFE, OMEGA]
        result = _create(model_name, fields)

        assert result.get("isError") is not True, f"create_model failed: {result}"
        assert result["fields"] == fields

        stored = call_tool("model_field_names", {"model_name": model_name})
        assert stored.get("isError") is not True, f"model_field_names failed: {stored}"
        assert stored["field_names"] == result["fields"]

    def test_case_insensitive_field_collision_rejected(self):
        model_name = f"NameFieldCase{unique_id()}"
        text = _error_text(_create(model_name, ["Front", "Back", "back"]))

        assert 'Field names "Back" and "back" collide' in text, text
        assert "case-insensitively" in text, text
        assert model_name not in _model_names()

    def test_model_name_with_quote_rejected(self):
        uid = unique_id()
        model_name = f'Name "Quoted" {uid}'
        text = _error_text(_create(model_name, ["Front", "Back"]))

        assert "Note type name" in text and "contains '\"'" in text, text
        assert f'would store "Name Quoted {uid}" instead' in text, text
        assert model_name not in _model_names()
        assert f"Name Quoted {uid}" not in _model_names()

    def test_case_insensitive_template_collision_rejected(self):
        model_name = f"NameTemplateCase{unique_id()}"
        text = _error_text(_create(model_name, ["Front", "Back"], [
            {"Name": "Card 1", "Front": "{{Front}}", "Back": "{{Back}}"},
            {"Name": "CARD 1", "Front": "{{Back}}", "Back": "{{Front}}"},
        ]))

        assert 'Card template names "Card 1" and "CARD 1" collide' in text, text
        assert model_name not in _model_names()

    def test_surrounding_whitespace_trimmed_and_stored_names_reported(self):
        model_name = f"NameTrimmed{unique_id()}"
        result = _create(f"  {model_name}  ", [" Front ", "Back  "], [
            {"Name": " Card 1 ", "Front": "{{Front}}", "Back": "{{Back}}"},
        ])

        assert result.get("isError") is not True, f"create_model failed: {result}"
        assert result["model_name"] == model_name
        assert result["fields"] == ["Front", "Back"]
        assert f'"{model_name}"' in result["message"]
        assert model_name in _model_names()

        stored = call_tool("model_field_names", {"model_name": model_name})
        assert stored.get("isError") is not True, f"model_field_names failed: {stored}"
        assert stored["field_names"] == result["fields"]

        templates = call_tool("model_templates", {"model_name": model_name})
        assert templates.get("isError") is not True, f"model_templates failed: {templates}"
        assert list(templates["templates"]) == ["Card 1"]
