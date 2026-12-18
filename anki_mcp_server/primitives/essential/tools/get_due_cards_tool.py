from typing import Annotated, Any
import logging

from pydantic import Field

from ....tool_decorator import Tool
from ....handler_wrappers import HandlerError, get_col
from .._home_schedule import home_queue_and_due
from ._render_helpers import render_question, render_answer

logger = logging.getLogger(__name__)


def _has_images(fields: list[str]) -> bool:
    """Check if any field contains image tags."""
    return any('<img ' in field.lower() or '<img>' in field.lower() for field in fields)


def _has_audio(fields: list[str]) -> bool:
    """Check if any field contains audio references."""
    return any('[sound:' in field.lower() for field in fields)


@Tool(
    "get_due_cards",
    "Retrieve the next single card due for review from a specified deck in true scheduler order. Reads the local collection as-is and does not sync with AnkiWeb, so reviews made on other devices since the last sync are not reflected. Returns one card per call to ensure correct scheduler interleaving. The deck_name parameter is required - you must specify which deck to study. For voice-mode review, use skip_images=True and/or skip_audio=True to filter out cards with media. Cards with media are temporarily buried (removed from queue) and can be unburied later using the card_unbury tool. Response includes has_images and has_audio flags for each card. deckName is the card's home deck; filteredDeckName is always present and is null unless the card is currently being studied from a filtered deck. "
    "The answer is omitted by default (no 'back' key) so a review session does not receive it before the user responds. Pass include_answer=True to also receive 'back' - for content analysis or editing, not for reviewing. front (and back, when requested) are rendered card HTML like present_card's question/answer, not raw note fields; front omits the note type CSS.",
    title="Next Due Card",
    write=True,
)
def get_due_cards(
    deck_name: Annotated[str, Field(description="Deck to pull the next due card from")],
    skip_images: Annotated[bool, Field(description="Bury and skip cards containing images")] = False,
    skip_audio: Annotated[bool, Field(description="Bury and skip cards containing audio")] = False,
    include_answer: Annotated[bool, Field(description="Also return the rendered answer ('back'), not just the question")] = False
) -> dict[str, Any]:
    from anki.consts import QUEUE_TYPE_NEW, QUEUE_TYPE_LRN, QUEUE_TYPE_REV

    col = get_col()

    # Select the specified deck
    deck = col.decks.by_name(deck_name)
    if not deck:
        raise HandlerError(
            f"Deck '{deck_name}' not found",
            hint="Check spelling or use list_decks to see available decks",
            deck_name=deck_name
        )
    col.decks.select(deck["id"])

    # Map queue type integers to human-readable names
    queue_names = {
        QUEUE_TYPE_NEW: "new",
        QUEUE_TYPE_LRN: "learning",
        QUEUE_TYPE_REV: "review"
    }

    # Track skipped cards when filtering
    skipped = {"images": 0, "audio": 0}

    # Safety limit to prevent infinite loops
    MAX_ITERATIONS = 100
    iteration = 0

    # Loop: fetch 1 card, check if it should be skipped, bury if needed, repeat
    found_card = None
    queued = None

    while iteration < MAX_ITERATIONS:
        iteration += 1

        # Fetch the next top card from the queue
        try:
            queued = col.sched.get_queued_cards(fetch_limit=1)
        except Exception as e:
            raise HandlerError(
                f"Failed to retrieve queued cards: {str(e)}",
                hint="Ensure a profile is open and the deck has due cards"
            )

        # If no cards are due, break
        if not queued.cards:
            break

        qc = queued.cards[0]

        try:
            # Get full card and note objects
            card = col.get_card(qc.card.id)
            note = card.note()

            # Check if card should be skipped
            fields = list(note.fields)
            should_skip = False

            if skip_images and _has_images(fields):
                skipped["images"] += 1
                should_skip = True
            if skip_audio and _has_audio(fields):
                skipped["audio"] += 1
                should_skip = True

            if should_skip:
                # Bury this card to remove it from the queue
                col.sched.bury_cards([card.id], manual=True)
                # Loop back to fetch the next card
                continue

            # Found a card that passes filters
        except Exception as e:
            logger.warning(f"Could not retrieve card {qc.card.id}: {e}")
            try:
                col.sched.bury_cards([qc.card.id], manual=True)
            except Exception:
                pass  # if even burying fails, safety limit will catch us
            continue

        try:
            # Rendered question (same as present_card) - never raw note fields,
            # so Cloze markup and templates don't leak through.
            front = render_question(card)
            back = render_answer(card) if include_answer else None
        except Exception as e:
            raise HandlerError(
                f"Failed to render card {card.id}: {e}",
                hint="A note type template or another add-on's field filter may be failing",
                card_id=card.id,
            )

        # Home deck. name_if_exists() -> None for a dangling deck id.
        # col.decks.get() defaults to default=True and would silently
        # return the Default deck instead.
        deck_name_str = col.decks.name_if_exists(card.current_deck_id()) or "Unknown"

        filtered_deck_name = None
        if card.odid:
            filtered_deck_name = col.decks.name_if_exists(card.did) or "Unknown"

        # Get model name
        model = note.note_type()
        model_name = model["name"] if model else "Unknown"

        # Get queue type name
        queue_type = queue_names.get(qc.queue, "unknown")

        # Always include has_images and has_audio flags
        has_images = _has_images(fields)
        has_audio = _has_audio(fields)

        _, due = home_queue_and_due(card.type, card.queue, card.due, card.odid, card.odue)

        found_card = {
            "cardId": card.id,
            "front": front,
            "deckName": deck_name_str,
            "filteredDeckName": filtered_deck_name,
            "modelName": model_name,
            "queueType": queue_type,
            "due": due,
            "interval": card.ivl,
            "factor": card.factor,
            "has_images": has_images,
            "has_audio": has_audio,
        }
        if include_answer:
            found_card["back"] = back
        break

    # If queued is None, we never successfully called get_queued_cards
    if queued is None:
        raise HandlerError(
            "Failed to retrieve any queued cards",
            hint="Ensure a profile is open and the deck has due cards"
        )

    # Calculate total cards available across all queues
    total_due = queued.new_count + queued.learning_count + queued.review_count

    # Build the cards list
    due_cards = [found_card] if found_card else []

    # Build response
    response = {
        "cards": due_cards,
        "counts": {
            "new": queued.new_count,
            "learning": queued.learning_count,
            "review": queued.review_count
        },
        "total": total_due,
        "returned": len(due_cards),
    }

    # Add skipped counts when filtering is active
    if skip_images or skip_audio:
        response["skipped"] = skipped
        if len(due_cards) == 0:
            if sum(skipped.values()) > 0:
                if iteration >= MAX_ITERATIONS:
                    response["message"] = f"Reached safety limit ({MAX_ITERATIONS} cards checked). All checked cards contain media. Use card_unbury to unbury cards or try without filters."
                else:
                    response["message"] = "All cards contain media. Use card_unbury to unbury cards or try without filters."
            else:
                response["message"] = "No cards are due for review."
        else:
            response["message"] = f"Next card in scheduler order (total {total_due} due cards, buried {sum(skipped.values())} cards with media)"
    else:
        if len(due_cards) == 0:
            response["message"] = "No cards are due for review."
        else:
            response["message"] = f"Next card in scheduler order (total {total_due} due cards)"

    return response
