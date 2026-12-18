from typing import Annotated, Any

from pydantic import Field

from ....tool_decorator import Tool
from ....handler_wrappers import HandlerError, get_col
from .._home_schedule import home_queue_and_due
from ._render_helpers import render_question_with_style, render_answer


@Tool(
    "present_card",
    "Retrieve a card's content for review. Returns the question only unless show_answer=true, so the answer can be withheld until the user has responded. "
    "This call does not rate the card; rating is a separate rate_card call. "
    "Returns a card object with card_id, question (rendered HTML, always returned), answer (rendered HTML, only when show_answer=true), deck_name, filtered_deck_name, note_type, and scheduling fields (interval, ease_factor, due, reviews, lapses). "
    "deck_name is the card's home deck; filtered_deck_name is always present and is null unless the card is currently being studied from a filtered deck.",
    title="Present Card",
)
def present_card(
    card_id: Annotated[int, Field(description="Card to present")],
    show_answer: Annotated[bool, Field(description="Include the rendered answer")] = False,
) -> dict[str, Any]:
    col = get_col()

    try:
        card = col.get_card(card_id)
    except Exception:
        raise HandlerError(
            f"Card not found with ID {card_id}",
            hint="Verify the card ID is correct using get_due_cards or cards_stats (find_notes returns note IDs, not card IDs)",
        )

    note = card.note()
    # name_if_exists() -> None for a dangling deck id. col.decks.get() defaults
    # to default=True and would silently return the Default deck instead.
    deck_name = col.decks.name_if_exists(card.current_deck_id()) or "Unknown"

    filtered_deck_name = None
    if card.odid:
        filtered_deck_name = col.decks.name_if_exists(card.did) or "Unknown"

    model = note.note_type()
    note_type = model["name"] if model else "Unknown"

    _, due = home_queue_and_due(card.type, card.queue, card.due, card.odid, card.odue)

    card_info = {
        "card_id": card.id,
        "deck_name": deck_name,
        "filtered_deck_name": filtered_deck_name,
        "question": render_question_with_style(card),
        "note_type": note_type,
        "due": due,
        "interval": card.ivl,
        "ease_factor": card.factor,
        "reviews": card.reps,
        "lapses": card.lapses,
    }

    if show_answer:
        card_info["answer"] = render_answer(card)

    return {"card": card_info}
