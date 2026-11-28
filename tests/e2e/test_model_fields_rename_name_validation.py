"""Tests for model_field_rename's name rules.

Renaming "Back" to "Ba:ck" used to be reported as a success while Anki,
which removes ':' from field names, kept the field as "Back". Such a name is
now refused and the note type is left unchanged; an accepted rename is
reported with the name Anki stored.

Each test creates a DISPOSABLE, uniquely-named model, left behind without
cleanup (same rationale as test_model_fields_rename.py).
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
    model_name = f"FieldsRenameNames{unique_id()}"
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


class TestModelFieldRenameNameValidation:
    def test_colon_rejected_and_fields_unchanged(self):
        model_name = _create_model(["Front", "Back"])

        text = _error_text(call_tool("model_field_rename", {
            "model_name": model_name,
            "field_name": "Back",
            "new_name": "Ba:ck",
        }))

        assert 'Field name "Ba:ck" contains \':\'' in text, text
        assert 'would store "Back" instead' in text, text
        assert _field_names(model_name) == ["Front", "Back"]

    def test_rename_reports_stored_name(self):
        model_name = _create_model(["Front", "Back"])

        result = call_tool("model_field_rename", {
            "model_name": model_name,
            "field_name": "Back",
            "new_name": " Answer ",
        })

        assert result.get("isError") is not True, f"Unexpected error: {result}"
        assert result["old_field_name"] == "Back"
        assert result["new_field_name"] == "Answer"
        assert result["fields"] == ["Front", "Answer"]
        assert 'to "Answer"' in result["message"]
        assert "{{Answer}}" in result["warning"]
        assert _field_names(model_name) == result["fields"]

    def test_stored_model_name_reported_for_other_letter_case(self):
        model_name = _create_model(["Front", "Back"])

        result = call_tool("model_field_rename", {
            "model_name": model_name.upper(),
            "field_name": "Back",
            "new_name": "Answer",
        })

        assert result.get("isError") is not True, f"Unexpected error: {result}"
        assert result["model_name"] == model_name
        assert f'model "{model_name}"' in result["message"]
        assert _field_names(model_name) == ["Front", "Answer"]
