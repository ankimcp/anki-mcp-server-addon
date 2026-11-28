"""Tests for create_model with conditional, filter and special template tags.

create_model leaves template validation to Anki: adding a note type parses
every template and refuses one that references a field the note type does not
have (counting fields used only in a conditional) or whose front references no
field. Valid tags (conditionals, filters, special fields) must therefore
succeed with no ``warnings`` key; a refused template must fail with a readable
hint and without leaving a note type behind.

Note types cannot be deleted through the MCP surface, so every model here is
uniquely named and simply left in the container.
"""
from __future__ import annotations

from .conftest import unique_id
from .helpers import call_tool


def _model_names() -> list[str]:
    result = call_tool("model_names")
    assert result.get("isError") is not True, f"model_names failed: {result}"
    return result["modelNames"]


def _error_text(result: dict) -> str:
    return " ".join(part.get("text", "") for part in result.get("content", []))


def _assert_clean_template_error(result: dict) -> None:
    assert result.get("isError") is True, f"expected an error: {result}"
    text = _error_text(result)
    assert "must be in in_order_fields" in text, text
    assert "<br>" not in text, text
    assert "\N{FIRST STRONG ISOLATE}" not in text and "\N{POP DIRECTIONAL ISOLATE}" not in text, text


class TestCreateModelTemplateTags:
    """Valid tags succeed; unknown fields and a fieldless front are refused with a readable hint."""

    def test_conditional_filter_and_special_tags_succeed_without_warnings(self):
        model_name = f"TemplateTags{unique_id()}"
        result = call_tool("create_model", {
            "model_name": model_name,
            "in_order_fields": ["Front", "Back", "Extra", "context"],
            "card_templates": [
                {
                    "Name": "Card 1",
                    "Front": (
                        "{{Front}}"
                        "{{#Extra}}<div>{{hint:Extra}}</div>{{/Extra}}"
                        "{{^context}}<i>no context</i>{{/context}}"
                        "{{type:Back}}"
                    ),
                    "Back": (
                        "{{FrontSide}}<hr id=answer>{{Back}}"
                        "{{#context}}<p>{{context}}</p>{{/context}}"
                        "{{type:Back}}"
                        "<div>{{Tags}} {{CardID}}</div>"
                    ),
                },
            ],
        })

        assert result.get("isError") is not True, f"create_model failed: {result}"
        assert "warnings" not in result
        assert result["model_name"] == model_name
        assert result["fields"] == ["Front", "Back", "Extra", "context"]
        assert result["template_count"] == 1
        assert model_name in _model_names()

    def test_unknown_field_reference_is_refused(self):
        model_name = f"TemplateUnknownField{unique_id()}"
        result = call_tool("create_model", {
            "model_name": model_name,
            "in_order_fields": ["Front", "Back"],
            "card_templates": [
                {
                    "Name": "Card 1",
                    "Front": "{{Front}}",
                    "Back": "{{FrontSide}}<hr id=answer>{{Back}} {{Nope}}",
                },
            ],
        })

        assert result.get("isError") is True, f"expected an error: {result}"
        assert "Nope" in str(result), result
        _assert_clean_template_error(result)
        assert model_name not in _model_names()

    def test_unknown_field_in_conditional_only_is_refused(self):
        model_name = f"TemplateUnknownConditional{unique_id()}"
        result = call_tool("create_model", {
            "model_name": model_name,
            "in_order_fields": ["Front", "Back"],
            "card_templates": [
                {
                    "Name": "Card 1",
                    "Front": "{{Front}}",
                    "Back": (
                        "{{FrontSide}}<hr id=answer>{{Back}}"
                        "{{#Nope}}<p>never shown</p>{{/Nope}}"
                    ),
                },
            ],
        })

        assert result.get("isError") is True, f"expected an error: {result}"
        assert "Nope" in str(result), result
        _assert_clean_template_error(result)
        assert model_name not in _model_names()

    def test_front_without_field_reference_is_refused(self):
        model_name = f"TemplateNoFrontField{unique_id()}"
        result = call_tool("create_model", {
            "model_name": model_name,
            "in_order_fields": ["Front", "Back"],
            "card_templates": [
                {
                    "Name": "Card 1",
                    "Front": "plain text, no field",
                    "Back": "{{Front}}<hr id=answer>{{Back}}",
                },
            ],
        })

        _assert_clean_template_error(result)
        assert model_name not in _model_names()
