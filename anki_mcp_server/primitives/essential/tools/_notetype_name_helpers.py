"""Name rules for tools that name note types, fields and card templates
(``create_model``, ``model_field_add``, ``model_field_rename``).

Anki never refuses most bad names; it quietly stores a different one when a
note type is saved (``rslib/src/notetype/mod.rs``, ``prepare_for_update``):

- ``"`` is removed from the note type name, and every name is normalized to
  Unicode NFC (``normalize_names``).
- Field names lose every ``:``, ``{``, ``}`` and ``"``, then surrounding
  whitespace and any leading run of ``#``, ``/``, ``^`` and whitespace
  (``rslib/src/notetype/fields.rs``, ``NoteField::fix_name``).
- Card template names lose every ``"`` (``rslib/src/notetype/templates.rs``,
  ``CardTemplate::fix_name``).
- Field names, and separately template names, that are equal ignoring case
  get ``+`` appended until unique (``ensure_names_unique``).
- A note type name already in use gets ``+`` appended
  (``ensure_notetype_name_unique``), or a ``-xxxxx`` suffix from pylib's
  ``ModelManager.ensure_name_unique``; both lookups ignore case.

Each of these would store a name the caller did not ask for, so the
validators below refuse such names up front, with a hint naming the problem.
Surrounding whitespace is trimmed and names are normalized to NFC here rather
than refused. NFC is exactly what Anki applies; Anki trims only field names,
and trimming note type and card template names too is this add-on's own
choice, for consistency.
"""
import enum
import unicodedata
from typing import Any, Iterable, Optional, Sequence

from ....handler_wrappers import HandlerError

FIELD_NAME_FORBIDDEN_CHARS = (":", "{", "}", '"')
FIELD_NAME_FORBIDDEN_START = ("#", "/", "^")
QUOTE = '"'

# Rust's char::is_whitespace (Unicode White_Space), which Anki trims with.
# Python's str.isspace() differs: it also matches U+001C-U+001F.
_WHITESPACE = "".join(
    chr(code)
    for code in (
        *range(0x09, 0x0E), 0x20, 0x85, 0xA0, 0x1680, *range(0x2000, 0x200B),
        0x2028, 0x2029, 0x202F, 0x205F, 0x3000,
    )
)

FIELD_NAME_RULES_DOC = (
    "Field names are trimmed of surrounding whitespace and Unicode-normalized "
    '(NFC); a field name must not contain : { } or " or start with #, / or ^, '
    "and field names that differ only in letter case count as the same name. "
    "A name that breaks these rules is refused, since Anki would store a "
    "different name."
)

NOTETYPE_NAME_RULES_DOC = (
    "Note type and card template names are trimmed and NFC-normalized; they "
    'must not contain ", and card template names that differ only in letter '
    "case count as the same name. A name that breaks these rules is refused."
)


class NameKind(enum.Enum):
    """What a name belongs to: its noun in messages and its error-data key."""

    FIELD = ("field", "field_name")
    TEMPLATE = ("card template", "template_name")
    NOTETYPE = ("note type", "model_name")

    def __init__(self, noun: str, data_key: str):
        self.noun = noun
        self.data_key = data_key

    @property
    def label(self) -> str:
        return self.noun[0].upper() + self.noun[1:]


def normalize_name(name: str) -> str:
    """Return ``name`` in NFC with surrounding whitespace trimmed."""
    return unicodedata.normalize("NFC", name).strip(_WHITESPACE)


def name_key(name: str) -> str:
    """Return the key two names share when Anki considers them the same
    (unicase, i.e. Unicode case folding).

    ``str.casefold()`` also equates a few pairs added in Unicode 13+ (e.g.
    U+A7C7/U+A7C8) that Anki's older unicase tables keep apart, so those are
    refused although Anki would store both; every pair Anki would rename is
    caught."""
    return unicodedata.normalize("NFC", name).casefold()


def clean_field_name(name: str) -> str:
    """Return the name Anki would store for field ``name`` (``""`` where Anki
    refuses it), mirroring ``normalize_names`` + ``NoteField::fix_name``."""
    without_forbidden = "".join(
        char for char in unicodedata.normalize("NFC", name)
        if char not in FIELD_NAME_FORBIDDEN_CHARS
    )
    return without_forbidden.strip(_WHITESPACE).lstrip(
        "".join(FIELD_NAME_FORBIDDEN_START) + _WHITESPACE
    )


def _quoted_chars(chars: Sequence[str]) -> str:
    quoted = [f"'{char}'" for char in chars]
    if len(quoted) == 1:
        return quoted[0]
    return f"{', '.join(quoted[:-1])} and {quoted[-1]}"


def _suggestion(what_anki_does: str, cleaned: str) -> str:
    if cleaned:
        return (
            f'{what_anki_does}, so it would store "{cleaned}" instead. '
            f'Use "{cleaned}" if that is the name you meant'
        )
    return f"{what_anki_does}, and nothing would be left of this one. Choose a different name"


def _invalid(kind: NameKind, name: str, message: str, hint: str, context: dict[str, Any]) -> HandlerError:
    return HandlerError(
        message,
        hint=hint,
        code="validation_error",
        **{kind.data_key: name, **context},
    )


def _require_not_blank(kind: NameKind, name: str, normalized: str, context: dict[str, Any]) -> None:
    if not normalized:
        raise _invalid(
            kind, name,
            f"{kind.label} name cannot be empty",
            f"Provide a {kind.noun} name that is not blank",
            context,
        )


def validate_field_name(name: str, **context: Any) -> str:
    """Return the field name to store: ``name`` in NFC, trimmed.

    The error data holds ``name`` under ``field_name`` plus ``context``
    (e.g. ``model_name``); a ``context`` key replaces the default one.

    Raises:
        HandlerError: If the name is blank, contains ``: { } "`` or starts
            with ``#``, ``/`` or ``^`` (checked in that order).
    """
    kind = NameKind.FIELD
    normalized = normalize_name(name)
    _require_not_blank(kind, name, normalized, context)

    forbidden = [char for char in FIELD_NAME_FORBIDDEN_CHARS if char in normalized]
    if forbidden:
        raise _invalid(
            kind, name,
            f'Field name "{name}" contains {_quoted_chars(forbidden)}',
            _suggestion(
                f"Anki removes {_quoted_chars(forbidden)} from field names",
                clean_field_name(name),
            ),
            context,
        )

    if normalized[0] in FIELD_NAME_FORBIDDEN_START:
        raise _invalid(
            kind, name,
            f"Field name \"{name}\" starts with '{normalized[0]}'",
            _suggestion(
                f"Anki strips {_quoted_chars(FIELD_NAME_FORBIDDEN_START)} from "
                "the start of a field name",
                clean_field_name(name),
            ),
            context,
        )
    return normalized


def _validate_quote_free_name(kind: NameKind, name: str, context: dict[str, Any]) -> str:
    normalized = normalize_name(name)
    _require_not_blank(kind, name, normalized, context)
    if QUOTE in normalized:
        raise _invalid(
            kind, name,
            f"{kind.label} name \"{name}\" contains '{QUOTE}'",
            _suggestion(
                f"Anki removes '{QUOTE}' from {kind.noun} names",
                normalize_name(normalized.replace(QUOTE, "")),
            ),
            context,
        )
    return normalized


def validate_template_name(name: str, **context: Any) -> str:
    """Return the card template name to store: ``name`` in NFC, trimmed.

    Raises:
        HandlerError: If the name is blank or contains ``"``.
    """
    return _validate_quote_free_name(NameKind.TEMPLATE, name, context)


def validate_notetype_name(name: str) -> str:
    """Return the note type name to store: ``name`` in NFC, trimmed.

    Raises:
        HandlerError: If the name is blank or contains ``"``.
    """
    return _validate_quote_free_name(NameKind.NOTETYPE, name, {})


def validate_unique_names(names: Sequence[str], kind: NameKind, **context: Any) -> None:
    """Reject the first pair of ``names`` (already validated) that Anki would
    treat as the same name.

    Raises:
        HandlerError: Naming both entries.
    """
    seen: dict[str, str] = {}
    for name in names:
        key = name_key(name)
        if key not in seen:
            seen[key] = name
            continue
        raise HandlerError(
            f'{kind.label} names "{seen[key]}" and "{name}" collide',
            hint=(
                f"Anki compares {kind.noun} names case-insensitively and would "
                'rename one of them by appending "+". Give each '
                f"{kind.noun} a distinct name"
            ),
            code="validation_error",
            **{f"{kind.data_key}s": list(names)},
            **context,
        )


def validate_field_name_free(
    name: str,
    existing: Iterable[str],
    model_name: str,
    renaming: Optional[str] = None,
) -> None:
    """Reject field ``name`` (already validated) if it matches one of the
    note type's ``existing`` field names ignoring case. ``renaming`` is the
    current name of the field being renamed, which is skipped, so a case-only
    rename is allowed.

    Raises:
        HandlerError: Naming the existing field.
    """
    existing = list(existing)
    names = {"field_name": name} if renaming is None else {"field_name": renaming, "new_name": name}
    for other in existing:
        if other == renaming:
            continue
        if name_key(other) == name_key(name):
            raise HandlerError(
                f'Field name "{name}" collides with existing field "{other}" '
                f'in model "{model_name}"',
                hint=(
                    f'A field named "{other}" already exists, and Anki compares '
                    "field names case-insensitively, so it would rename one of "
                    'them by appending "+". Choose a different name'
                ),
                code="validation_error",
                model_name=model_name,
                **names,
                available=existing,
            )
