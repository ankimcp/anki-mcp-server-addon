"""Unit tests for _notetype_name_helpers -- the note type, field and card
template name rules shared by ``create_model``, ``model_field_add`` and
``model_field_rename``.

Pure-logic tests: no Docker, no running Anki. The expected stored names mirror
rslib (``NoteField::fix_name``, ``CardTemplate::fix_name``,
``Notetype::prepare_for_update``, ``ensure_names_unique``), and were checked
against Anki 25.09.5 on a scratch collection.

``conftest.py`` stubs ``anki_mcp_server.primitives`` as a non-package, so the
helper is loaded as a single file under its real dotted name, exactly as
``test_deck_name_helpers.py`` does.
"""
from __future__ import annotations

import importlib.util
import unicodedata
from pathlib import Path

import pytest

from anki_mcp_server.handler_wrappers import HandlerError

_HELPER_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "anki_mcp_server" / "primitives" / "essential" / "tools" / "_notetype_name_helpers.py"
)
_spec = importlib.util.spec_from_file_location(
    "anki_mcp_server.primitives.essential.tools._notetype_name_helpers", _HELPER_PATH
)
_helpers = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_helpers)

NameKind = _helpers.NameKind
FIELD_NAME_RULES_DOC = _helpers.FIELD_NAME_RULES_DOC
NOTETYPE_NAME_RULES_DOC = _helpers.NOTETYPE_NAME_RULES_DOC
clean_field_name = _helpers.clean_field_name
normalize_name = _helpers.normalize_name
validate_field_name = _helpers.validate_field_name
validate_template_name = _helpers.validate_template_name
validate_notetype_name = _helpers.validate_notetype_name
validate_unique_names = _helpers.validate_unique_names
validate_field_name_free = _helpers.validate_field_name_free

NFD_CAFE = "Cafe\N{COMBINING ACUTE ACCENT}"
NFC_CAFE = "Caf\N{LATIN SMALL LETTER E WITH ACUTE}"


def _error(func, *args, **kwargs) -> HandlerError:
    with pytest.raises(HandlerError) as exc:
        func(*args, **kwargs)
    assert exc.value.code == "validation_error"
    return exc.value


# ---------------------------------------------------------------------------
# clean_field_name: a mirror of what Anki stores
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,stored",
    [
        # Anki's own example (rslib/src/notetype/fields.rs, test `name`).
        ('  # /^ t:e{s"t} field name #/^  ', "test field name #/^"),
        ("A:B", "AB"),
        ("{X}", "X"),
        ('"Q"', "Q"),
        ("#Lead", "Lead"),
        ("# Lead", "Lead"),
        ("/^#Multi", "Multi"),
        ("^Caret", "Caret"),
        (" Spaced ", "Spaced"),
        ("Trail#", "Trail#"),
        ("Mid #x", "Mid #x"),
        ("Inner  space", "Inner  space"),
        ("a^b", "a^b"),
        (":{}", ""),
        ("#/^", ""),
        ("\t\n", ""),
        (NFD_CAFE, NFC_CAFE),
        ("\N{NO-BREAK SPACE}Nbsp\N{IDEOGRAPHIC SPACE}", "Nbsp"),
        # Rust's trim() keeps U+001C-U+001F, which Python's str.strip() removes.
        ("\x1cFS\x1c", "\x1cFS\x1c"),
        ("\N{ZERO WIDTH SPACE}ZW", "\N{ZERO WIDTH SPACE}ZW"),
    ],
)
def test_clean_field_name_mirrors_anki(raw, stored):
    assert clean_field_name(raw) == stored


# ---------------------------------------------------------------------------
# validate_field_name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,stored",
    [
        ("Front", "Front"),
        (" Spaced ", "Spaced"),
        ("Trail#", "Trail#"),
        ("Trail/^", "Trail/^"),
        ("Inner  space", "Inner  space"),
        ("Mid #x", "Mid #x"),
        ("\x1cFS\x1c", "\x1cFS\x1c"),
    ],
)
def test_valid_field_name_returned_trimmed(raw, stored):
    assert validate_field_name(raw) == stored


def test_field_name_normalized_to_nfc():
    stored = validate_field_name(f" {NFD_CAFE} ")
    assert stored == NFC_CAFE
    assert unicodedata.is_normalized("NFC", stored)


@pytest.mark.parametrize("raw", ["", " ", "\t\n", "\N{IDEOGRAPHIC SPACE}"])
def test_blank_field_name_rejected(raw):
    error = _error(validate_field_name, raw, model_name="M")
    assert error.message == "Field name cannot be empty"
    assert error.hint == "Provide a field name that is not blank"
    assert error.data == {"field_name": raw, "model_name": "M"}


@pytest.mark.parametrize(
    "raw,listed,suggested",
    [
        ("A:B", "':'", "AB"),
        ("{X}", "'{' and '}'", "X"),
        ('"Q"', "'\"'", "Q"),
        ('  # /^ t:e{s"t} field name #/^  ', "':', '{', '}' and '\"'", "test field name #/^"),
        ("#{X}", "'{' and '}'", "X"),
    ],
)
def test_forbidden_character_rejected_with_suggestion(raw, listed, suggested):
    error = _error(validate_field_name, raw, model_name="M")
    assert error.message == f'Field name "{raw}" contains {listed}'
    assert error.hint == (
        f"Anki removes {listed} from field names, so it would store "
        f'"{suggested}" instead. Use "{suggested}" if that is the name you meant'
    )
    assert error.data == {"field_name": raw, "model_name": "M"}


def test_forbidden_characters_only_rejected_without_suggestion():
    error = _error(validate_field_name, ":{}")
    assert error.message == "Field name \":{}\" contains ':', '{' and '}'"
    assert error.hint == (
        "Anki removes ':', '{' and '}' from field names, and nothing would be "
        "left of this one. Choose a different name"
    )


@pytest.mark.parametrize(
    "raw,char,suggested",
    [
        ("#Lead", "#", "Lead"),
        ("/Lead", "/", "Lead"),
        ("^Lead", "^", "Lead"),
        ("  # Lead", "#", "Lead"),
        ("/^#Multi", "/", "Multi"),
    ],
)
def test_forbidden_start_rejected_with_suggestion(raw, char, suggested):
    error = _error(validate_field_name, raw)
    assert error.message == f"Field name \"{raw}\" starts with '{char}'"
    assert error.hint == (
        "Anki strips '#', '/' and '^' from the start of a field name, so it "
        f'would store "{suggested}" instead. Use "{suggested}" if that is the '
        "name you meant"
    )


@pytest.mark.parametrize("raw", ["#/^", "# ", "^"])
def test_forbidden_start_only_rejected_without_suggestion(raw):
    error = _error(validate_field_name, raw)
    assert "starts with" in error.message
    assert error.hint.endswith("and nothing would be left of this one. Choose a different name")


def test_context_key_replaces_default_data_key():
    error = _error(validate_field_name, "Ba:ck", model_name="M", field_name="Back", new_name="Ba:ck")
    assert error.data == {"field_name": "Back", "model_name": "M", "new_name": "Ba:ck"}


# ---------------------------------------------------------------------------
# validate_template_name / validate_notetype_name
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("validate", [validate_template_name, validate_notetype_name])
@pytest.mark.parametrize(
    "raw,stored",
    [
        ("Card 1", "Card 1"),
        (" Card 1 ", "Card 1"),
        ("Mo:del {x} #y", "Mo:del {x} #y"),
        ("#Lead", "#Lead"),
        (NFD_CAFE, NFC_CAFE),
    ],
)
def test_valid_quote_free_name_returned_trimmed(validate, raw, stored):
    assert validate(raw) == stored


@pytest.mark.parametrize(
    "validate,label,noun,key",
    [
        (validate_template_name, "Card template", "card template", "template_name"),
        (validate_notetype_name, "Note type", "note type", "model_name"),
    ],
)
class TestQuoteFreeNames:
    def test_quote_rejected_with_suggestion(self, validate, label, noun, key):
        error = _error(validate, 'Card "1"')
        assert error.message == f"{label} name \"Card \"1\"\" contains '\"'"
        assert error.hint == (
            f"Anki removes '\"' from {noun} names, so it would store \"Card 1\" "
            'instead. Use "Card 1" if that is the name you meant'
        )
        assert error.data == {key: 'Card "1"'}

    def test_suggestion_is_trimmed(self, validate, label, noun, key):
        assert '"Card"' in _error(validate, 'Card "').hint

    @pytest.mark.parametrize("raw", ['""', ' " '])
    def test_only_quotes_rejected_without_suggestion(self, validate, label, noun, key, raw):
        error = _error(validate, raw)
        assert error.hint == (
            f"Anki removes '\"' from {noun} names, and nothing would be left of "
            "this one. Choose a different name"
        )

    @pytest.mark.parametrize("raw", ["", "  "])
    def test_blank_rejected(self, validate, label, noun, key, raw):
        error = _error(validate, raw)
        assert error.message == f"{label} name cannot be empty"
        assert error.hint == f"Provide a {noun} name that is not blank"


def test_template_name_context_in_data():
    error = _error(validate_template_name, '"', model_name="M")
    assert error.data == {"template_name": '"', "model_name": "M"}


# ---------------------------------------------------------------------------
# validate_unique_names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "first,second",
    [
        ("AB", "ab"),
        ("AB", "AB"),
        ("\N{LATIN SMALL LETTER SHARP S}", "SS"),
        ("\N{KELVIN SIGN}", "k"),
        ("\N{GREEK CAPITAL LETTER SIGMA}", "\N{GREEK SMALL LETTER FINAL SIGMA}"),
        (NFC_CAFE, NFD_CAFE.upper()),
    ],
)
def test_case_insensitive_collision_rejected(first, second):
    names = ["Front", first, second]
    error = _error(validate_unique_names, names, NameKind.FIELD, model_name="M")
    assert error.message == f'Field names "{first}" and "{second}" collide'
    assert error.hint == (
        "Anki compares field names case-insensitively and would rename one of "
        'them by appending "+". Give each field a distinct name'
    )
    assert error.data == {"field_names": names, "model_name": "M"}


def test_first_collision_reported():
    error = _error(validate_unique_names, ["a", "b", "B", "A"], NameKind.FIELD)
    assert error.message == 'Field names "b" and "B" collide'


def test_template_collision_uses_template_wording():
    error = _error(validate_unique_names, ["Card 1", "card 1"], NameKind.TEMPLATE)
    assert error.message == 'Card template names "Card 1" and "card 1" collide'
    assert "Give each card template a distinct name" in error.hint
    assert error.data == {"template_names": ["Card 1", "card 1"]}


@pytest.mark.parametrize(
    "names",
    [
        ["Front", "Back"],
        ["A", "B", "C"],
        # Anki's unicase does not fold dotted capital I to plain i.
        ["\N{LATIN CAPITAL LETTER I WITH DOT ABOVE}", "i"],
        [],
    ],
)
def test_distinct_names_accepted(names):
    assert validate_unique_names(names, NameKind.FIELD) is None


# ---------------------------------------------------------------------------
# validate_field_name_free
# ---------------------------------------------------------------------------


def test_new_field_name_free():
    assert validate_field_name_free("Hint", ["Front", "Back"], "M") is None


@pytest.mark.parametrize("name", ["Front", "front", "FRONT"])
def test_new_field_collides_with_existing(name):
    error = _error(validate_field_name_free, name, ["Front", "Back"], "M")
    assert error.message == f'Field name "{name}" collides with existing field "Front" in model "M"'
    assert error.hint == (
        'A field named "Front" already exists, and Anki compares field names '
        'case-insensitively, so it would rename one of them by appending "+". '
        "Choose a different name"
    )
    assert error.data == {"model_name": "M", "field_name": name, "available": ["Front", "Back"]}


def test_existing_names_compared_in_nfc():
    with pytest.raises(HandlerError):
        validate_field_name_free(NFC_CAFE, [NFD_CAFE], "M")


def test_rename_excludes_the_field_being_renamed():
    assert validate_field_name_free("back", ["Front", "Back"], "M", renaming="Back") is None
    assert validate_field_name_free("Back", ["Front", "Back"], "M", renaming="Back") is None


def test_rename_onto_another_field_rejected():
    error = _error(validate_field_name_free, "front", ["Front", "Back"], "M", renaming="Back")
    assert error.message == 'Field name "front" collides with existing field "Front" in model "M"'
    assert error.data == {
        "model_name": "M",
        "field_name": "Back",
        "new_name": "front",
        "available": ["Front", "Back"],
    }


def test_existing_accepts_any_iterable():
    with pytest.raises(HandlerError):
        validate_field_name_free("a", iter(["A"]), "M")


# ---------------------------------------------------------------------------
# normalize_name / FIELD_NAME_RULES_DOC / NOTETYPE_NAME_RULES_DOC
# ---------------------------------------------------------------------------


def test_normalize_name_trims_and_composes():
    assert normalize_name(f"\N{EM SPACE}{NFD_CAFE}\n") == NFC_CAFE


def test_field_name_rules_doc_mentions_every_rule():
    for fragment in (': { } or "', "#, / or ^", "letter case", "trimmed", "NFC", "refused"):
        assert fragment in FIELD_NAME_RULES_DOC


def test_field_name_rules_doc_names_only_field_rules():
    assert "note type" not in FIELD_NAME_RULES_DOC.lower()
    assert "template" not in FIELD_NAME_RULES_DOC.lower()


def test_notetype_name_rules_doc_mentions_every_rule():
    for fragment in ("Note type and card template names", 'contain "', "letter case", "trimmed", "NFC", "refused"):
        assert fragment in NOTETYPE_NAME_RULES_DOC
