"""Add a field to a note type (model)."""
from typing import Any, Optional

from ......handler_wrappers import HandlerError, get_col
from ..._model_helpers import get_model_copy_or_raise
from ..._notetype_name_helpers import validate_field_name, validate_field_name_free
from ._helpers import FULL_SYNC_WARNING, field_names


def add_field_impl(model_name: str, field_name: str, index: Optional[int] = None) -> dict[str, Any]:
    col = get_col()

    model = get_model_copy_or_raise(col, model_name)
    # The lookup ignores case, so report the note type's stored spelling.
    stored_model_name = model["name"]
    existing = field_names(model)

    # --- Pre-flight validation (before touching the backend) ---
    # Anki would otherwise store a cleaned or "+"-suffixed name the caller
    # did not ask for.
    name = validate_field_name(field_name, model_name=stored_model_name)
    validate_field_name_free(name, existing, stored_model_name)

    # index is an insertion point: 0..len inclusive (len == append at the end).
    if index is not None and not (0 <= index <= len(existing)):
        raise HandlerError(
            f"index {index} is out of range",
            hint=f"index must be between 0 and {len(existing)} (inclusive) to add a field; "
                 "omit it to append at the end",
            model_name=stored_model_name,
            field_count=len(existing),
            available=existing,
        )

    # --- Mutate the copy, then persist ---
    new_field = col.models.new_field(name)
    col.models.add_field(model, new_field)  # appended at the end
    if index is not None and index != len(existing):
        # new_field is the same object that was appended, so identity-based
        # reposition resolves it correctly.
        col.models.reposition_field(model, new_field, index)

    col.models.update_dict(model)

    # update_dict() does not re-read, so `model` still holds what was sent.
    stored_fields = field_names(col.models.get(model["id"]))
    stored_name = stored_fields[len(existing) if index is None else index]

    return {
        "model_name": stored_model_name,
        "field_name": stored_name,
        "fields": stored_fields,
        "message": f'Added field "{stored_name}" to model "{stored_model_name}"',
        "warning": FULL_SYNC_WARNING,
    }
