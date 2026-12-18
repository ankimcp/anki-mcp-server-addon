"""Delete deck tool - remove a normal deck and its subdecks."""
from typing import Annotated, Any, Optional

from pydantic import Field

from ....handler_wrappers import HandlerError, get_col
from ....tool_decorator import Tool

DEFAULT_DECK_ID = 1


def _plural(count: int) -> str:
    return "" if count == 1 else "s"


def _find_deck(col: Any, deck_name: str, deck_id: Optional[int]) -> dict[str, Any]:
    """Look up the deck by exactly one of name or id; never creates a deck."""
    has_name = bool(deck_name.strip())
    if has_name == (deck_id is not None):
        raise HandlerError(
            "Provide exactly one of deck_name or deck_id",
            hint="list_decks lists deck names and IDs",
            code="validation_error",
        )

    if has_name:
        # id_for_name() is a case-insensitive lookup; decks.id() would create the deck.
        found_id = col.decks.id_for_name(deck_name)
        deck = col.decks.get_legacy(found_id) if found_id else None
        if deck is None:
            raise HandlerError(
                f'Deck "{deck_name}" not found',
                hint="list_decks lists the available decks",
                code="not_found",
                deck_name=deck_name,
            )
        return deck

    deck = col.decks.get_legacy(deck_id)
    if deck is None:
        raise HandlerError(
            f"Deck {deck_id} not found",
            hint="list_decks lists the available decks",
            code="not_found",
            deck_id=deck_id,
        )
    return deck


def _check_deletable(deck: dict[str, Any], tree: list[dict[str, Any]]) -> None:
    if deck.get("dyn"):
        raise HandlerError(
            f'"{deck["name"]}" is a filtered deck',
            hint="filtered_deck_delete deletes a filtered deck and returns its cards to their home decks",
            code="validation_error",
            deck_id=deck["id"],
            deck_name=deck["name"],
        )
    # Anki never removes the default deck: it would delete its cards and only
    # reset its name. It may have been renamed into a subdeck of the target.
    default = next((d for d in tree if d["id"] == DEFAULT_DECK_ID), None)
    if default is not None:
        raise HandlerError(
            f'The default deck ("{default["name"]}") cannot be deleted',
            hint="Anki keeps the default deck (ID 1); it is hidden in Anki's deck list while empty",
            code="validation_error",
            deck_id=deck["id"],
            deck_name=deck["name"],
        )


def _cards_in_tree(col: Any, tree: list[dict[str, Any]]) -> int:
    """Count the cards Anki would delete with these decks.

    Anki deletes every card whose deck (``did``) or home deck (``odid``) is
    one of the normal decks; a filtered subdeck's other cards go back to
    their home decks (rslib ``remove_single_deck``).
    """
    normal_ids = [d["id"] for d in tree if not d.get("dyn")]
    placeholders = ",".join("?" * len(normal_ids))
    return col.db.scalar(
        f"select count() from cards where did in ({placeholders}) or odid in ({placeholders})",
        *normal_ids,
        *normal_ids,
    )


@Tool(
    "delete_deck",
    "Delete an empty normal deck together with all of its subdecks, by name "
    "or ID. Only a deck tree with no cards (in the deck or any subdeck) is "
    "deleted; a tree holding any card is refused and nothing is deleted (a "
    "card whose home deck is in the tree counts even while it sits in a "
    "filtered deck elsewhere). This "
    "tool never deletes a card or note: move the cards out with "
    "card_change_deck or delete them with delete_notes first. Parent decks "
    "are never deleted. Cards in a filtered subdeck that belong to a deck "
    "outside the tree return to their home deck. The default deck (ID 1) and "
    "filtered decks cannot be deleted; filtered_deck_delete deletes a "
    "filtered deck. Returns deleted_decks (full names, the deck first, then "
    "its subdecks) and message.",
    title="Delete Deck",
    write=True,
    idempotent_hint=True,
)
def delete_deck(
    deck_name: Annotated[
        str,
        Field(description='Deck name, including any "Parent::Child" path; omit when deck_id is given'),
    ] = "",
    deck_id: Annotated[
        Optional[int],
        Field(description="Deck ID; omit when deck_name is given"),
    ] = None,
) -> dict[str, Any]:
    col = get_col()
    deck = _find_deck(col, deck_name, deck_id)
    child_ids = [child_id for _, child_id in col.decks.children(deck["id"])]
    children = [col.decks.get_legacy(child_id) for child_id in child_ids]
    tree = [deck] + [child for child in children if child is not None]
    _check_deletable(deck, tree)

    card_count = _cards_in_tree(col, tree)
    if card_count:
        raise HandlerError(
            f'Deck "{deck["name"]}" and its subdecks hold {card_count} '
            f"card{_plural(card_count)}, so it was not deleted",
            hint=(
                "delete_deck only deletes empty decks: move the cards to another "
                "deck with card_change_deck, or delete them with delete_notes, "
                "then try again. A card that sits in a filtered deck still counts "
                "for its home deck; card_change_deck moves it out of the "
                "filtered deck too"
            ),
            code="validation_error",
            deck_id=deck["id"],
            deck_name=deck["name"],
            card_count=card_count,
        )

    col.decks.remove([deck["id"]])
    subdeck_count = len(tree) - 1
    subdecks = (
        f" and {subdeck_count} subdeck{_plural(subdeck_count)}" if subdeck_count else ""
    )
    return {
        "deleted_decks": [d["name"] for d in tree],
        "message": f'Deleted deck "{deck["name"]}"{subdecks}',
    }
