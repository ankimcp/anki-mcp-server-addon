"""Tests for model_field_add's name rules.

A name Anki would store differently (':' removed, '+' appended to a
case-insensitive duplicate) is refused and the note type is left unchanged;
an accepted name is reported as stored.

Each test creates a DISPOSABLE, uniquely-named model, left behind without
cleanup (same rationale as test_model_fields_add.py).
"""
from __future__ import annotations

from .conftest import unique_id
from .helpers import call_tool

CARD_TEMPLATES = [
    {
        "Name": "Card 1",
        "Front": "{{Front}}",
        "Back": "{{FrontSide}}<hr id=\"answer\">{{Back}}",
    },
]


def _create_model(fields: list[str]) -> str:
    model_name = f"FieldsAddNames{unique_id()}"
    result = call_tool("create_model", {
        "model_name": model_name,
        "in_order_fields": fields,
        "card_templates": CARD_TEMPLATES,
    })
    assert result.get("isError") is not True, f"create_model failed: {result}"
    return model_name


def _field_names(model_name: str) -> list[str]:
    result = call_tool("model_field_names", {"model_name": model_name})
    assert result.get("isError") is not True, f"model_field_names failed: {result}"
    return result["field_names"]


def _error_text(result: dict) -> str:
    assert result.get("isError") is True, f"expected an error: {result}"
    return " ".join(part.get("text", "") for part in result.get("content", []))


class TestModelFieldAddNameValidation:
    def test_colon_rejected_and_fields_unchanged(self):
        model_name = _create_model(["Front", "Back", "AB"])

        text = _error_text(call_tool("model_field_add", {
            "model_name": model_name,
            "field_name": "A:B",
        }))

        assert 'Field name "A:B" contains \':\'' in text, text
        assert 'would store "AB" instead' in text, text
        assert _field_names(model_name) == ["Front", "Back", "AB"]

    def test_case_insensitive_collision_rejected_and_fields_unchanged(self):
        model_name = _create_model(["Front", "Back", "Extra"])

        text = _error_text(call_tool("model_field_add", {
            "model_name": model_name,
            "field_name": "EXTRA",
        }))

        assert 'Field name "EXTRA" collides with existing field "Extra"' in text, text
        assert "case-insensitively" in text, text
        assert _field_names(model_name) == ["Front", "Back", "Extra"]

    def test_trimmed_name_reported_as_stored(self):
        model_name = _create_model(["Front", "Back"])

        result = call_tool("model_field_add", {
            "model_name": model_name,
            "field_name": "  Hint  ",
            "index": 1,
        })

        assert result.get("isError") is not True, f"Unexpected error: {result}"
        assert result["field_name"] == "Hint"
        assert result["fields"] == ["Front", "Hint", "Back"]
        assert '"Hint"' in result["message"]
        assert _field_names(model_name) == result["fields"]

    def test_stored_model_name_reported_for_other_letter_case(self):
        model_name = _create_model(["Front", "Back"])

        result = call_tool("model_field_add", {
            "model_name": model_name.upper(),
            "field_name": "Hint",
        })

        assert result.get("isError") is not True, f"Unexpected error: {result}"
        assert result["model_name"] == model_name
        assert f'model "{model_name}"' in result["message"]
        assert _field_names(model_name) == ["Front", "Back", "Hint"]
