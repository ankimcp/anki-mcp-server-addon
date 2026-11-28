import re
from typing import Annotated, Any, Optional

from pydantic import Field

from ....tool_decorator import Tool
from ....handler_wrappers import HandlerError, get_col
from ....schema_state import FULL_SYNC_FLAG_DOC, attach_full_sync_flag

# Covers every reason rslib's check_templates refuses a new note type: unknown
# field, unbalanced conditional (parse error), front with no field, duplicate
# front, and a cloze note type without a cloze filter.
_TEMPLATE_REJECTED_HINT = (
    "Nothing was created. Every field named in {{Field}}, {{filter:Field}}, "
    "{{#Field}} or {{^Field}} must be in in_order_fields or be a special field "
    "such as FrontSide or Tags. Each {{#Field}}/{{^Field}} needs a matching "
    "{{/Field}} in nesting order; a message that points to the preview means "
    "one is unbalanced. Each Front must reference a field or special field and "
    "differ from the other Fronts. A cloze note type needs {{cloze:Field}} on "
    "both sides of its first template."
)

_BR_TAG = re.compile(r"<br\s*/?>", re.IGNORECASE)
_BIDI_ISOLATES = str.maketrans(
    "", "", "\N{FIRST STRONG ISOLATE}\N{POP DIRECTIONAL ISOLATE}"
)


def _clean_anki_message(message: str) -> str:
    """Drop the <br> and Unicode isolate marks Anki's localized errors carry."""
    return _BR_TAG.sub(" ", message).translate(_BIDI_ISOLATES).strip()


@Tool(
    "create_model",
    "Create a new note type (model) in Anki with custom fields, card templates, and styling. Useful for creating specialized models like RTL (Right-to-Left) language models for Hebrew, Arabic, etc. Each model defines the structure of notes and how cards are generated from them. "
    "Returns model_id, fields list, and template_count.\n\n"
    + FULL_SYNC_FLAG_DOC
    + " Creating a note type does not itself modify the schema, so this is "
      "typically false unless the collection was already dirty.",
    title="Create Note Type",
    write=True,
    destructive_hint=False,
)
def create_model(
    model_name: Annotated[str, Field(description="Name for the new note type; must not already exist")],
    in_order_fields: Annotated[list[str], Field(description="Field names in order")],
    card_templates: Annotated[list[dict[str, str]], Field(description="Card templates, each a dict with 'Name', 'Front', and 'Back' keys")],
    css: Annotated[Optional[str], Field(description="Stylesheet applied to cards of this model")] = None,
    is_cloze: Annotated[bool, Field(description="Whether this is a cloze-deletion note type")] = False,
) -> dict[str, Any]:
    from anki.errors import CardTypeError

    col = get_col()

    if not model_name or not model_name.strip():
        raise HandlerError("Model name cannot be empty")

    if not in_order_fields or len(in_order_fields) == 0:
        raise HandlerError("At least one field is required")

    if not card_templates or len(card_templates) == 0:
        raise HandlerError("At least one card template is required")

    existing_model = col.models.by_name(model_name)
    if existing_model is not None:
        raise HandlerError(
            f'Model "{model_name}" already exists',
            hint="A model with this name already exists. Use a different name or use model_names tool to see existing models.",
            model_name=model_name,
        )

    for field_name in in_order_fields:
        if not field_name or not field_name.strip():
            raise HandlerError("Field names cannot be empty")

    for i, template in enumerate(card_templates):
        if "Name" not in template or not template["Name"]:
            raise HandlerError(f"Template {i} missing required 'Name' field")
        if "Front" not in template or not template["Front"]:
            raise HandlerError(f"Template {i} ('{template.get('Name', 'unnamed')}') missing required 'Front' field")
        if "Back" not in template or not template["Back"]:
            raise HandlerError(f"Template {i} ('{template.get('Name', 'unnamed')}') missing required 'Back' field")

    mm = col.models

    # ModelManager has no new_cloze() -- it only exposes new()/new_field()/
    # new_template(). A cloze note type is just a stock notetype whose "type"
    # is MODEL_CLOZE (schema11 maps the "type" key onto rslib's
    # NotetypeConfig.kind), so flip it after new(). Mirrors AnkiConnect's
    # createModel.
    model = mm.new(model_name)
    if is_cloze:
        from anki.consts import MODEL_CLOZE

        model["type"] = MODEL_CLOZE

    # mm.new() returns the stock Basic notetype with "flds"/"tmpls" already
    # emptied, so these two removal loops are no-ops on a fresh model; they
    # stay as a guard in case a future Anki changes that. The caller's
    # in_order_fields / card_templates therefore become THE fields/templates.
    for field in model["flds"][:]:
        mm.remove_field(model, field)

    for field_name in in_order_fields:
        field = mm.new_field(field_name)
        mm.add_field(model, field)

    for template in model["tmpls"][:]:
        mm.remove_template(model, template)

    for template_dict in card_templates:
        template = mm.new_template(template_dict["Name"])
        template["qfmt"] = template_dict["Front"]
        template["afmt"] = template_dict["Back"]
        mm.add_template(model, template)

    if css:
        model["css"] = css

    # Adding a NEW notetype is not a schema change, so it never forces a one-way
    # full sync (unlike adding/removing/reordering fields or templates on an
    # EXISTING notetype -- see model_field_add). rslib's add_notetype_inner never
    # calls set_schema_modified. No full-sync warning belongs in the response.
    # add() persists the notetype and backfills the assigned id in place; a
    # trailing save() would only issue a second, identical write.
    try:
        mm.add(model)
    except CardTypeError as exc:
        raise HandlerError(
            f"Anki rejected the card templates: {_clean_anki_message(str(exc))}",
            hint=_TEMPLATE_REJECTED_HINT,
            code="validation_error",
            model_name=model_name,
        ) from exc

    model_id = model.get("id")

    response: dict[str, Any] = {
        "model_name": model_name,
        "model_id": model_id,
        "fields": in_order_fields,
        "template_count": len(card_templates),
        "has_css": bool(css),
        "is_cloze": is_cloze,
        "message": (
            f'Successfully created model "{model_name}" with '
            f'{len(in_order_fields)} fields and {len(card_templates)} template(s)'
        ),
    }

    # Read the collection's ACTUAL post-write state -- never hardcoded. Adding a
    # notetype does not set the flag, but an earlier operation may already have.
    return attach_full_sync_flag(response, col)
