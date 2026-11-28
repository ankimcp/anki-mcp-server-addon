"""Rename a field on a note type (model)."""
from typing import Any

from ......handler_wrappers import get_col
from ..._model_helpers import get_model_copy_or_raise
from ..._notetype_name_helpers import validate_field_name, validate_field_name_free
from ._helpers import RENAME_SYNC_NOTE, field_names, resolve_field_or_raise


def rename_field_impl(model_name: str, field_name: str, new_name: str) -> dict[str, Any]:
    col = get_col()

    model = get_model_copy_or_raise(col, model_name)
    # The lookup ignores case, so report the note type's stored spelling.
    stored_model_name = model["name"]

    # --- Pre-flight validation (before touching the backend) ---
    # Anki would otherwise store a cleaned or "+"-suffixed name the caller
    # did not ask for.
    target = validate_field_name(
        new_name, model_name=stored_model_name, field_name=field_name, new_name=new_name
    )

    # Resolve from the SAME copy so the identity-based rename finds the field.
    field = resolve_field_or_raise(col, model, stored_model_name, field_name)

    # A collision with a DIFFERENT field is refused; a case-only change of the
    # SAME field (e.g. "front" -> "Front") is allowed.
    validate_field_name_free(target, field_names(model), stored_model_name, renaming=field_name)

    # --- Mutate the copy, then persist ---
    col.models.rename_field(model, field, target)
    col.models.update_dict(model)

    # update_dict() does not re-read, so `model` still holds what was sent.
    stored_fields = field_names(col.models.get(model["id"]))
    stored_name = stored_fields[field["ord"]]

    return {
        "model_name": stored_model_name,
        "old_field_name": field_name,
        "new_field_name": stored_name,
        "fields": stored_fields,
        "message": f'Renamed field "{field_name}" to "{stored_name}" in model "{stored_model_name}"',
        "warning": (
            f"Card template references to {{{{{field_name}}}}} were rewritten to "
            f"{{{{{stored_name}}}}}. " + RENAME_SYNC_NOTE
        ),
    }
