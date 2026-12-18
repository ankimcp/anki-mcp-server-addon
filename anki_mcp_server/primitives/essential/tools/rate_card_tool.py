from typing import Annotated, Any
from datetime import date, datetime, timedelta
import time

from pydantic import Field

from ....tool_decorator import Tool
from ....handler_wrappers import HandlerError, get_col
from ._ease_names import ease_name


def _count(n: int, unit: str) -> str:
    return f"{n} {unit}" if n == 1 else f"{n} {unit}s"


def _format_seconds(seconds: int) -> str:
    if seconds <= 0:
        return "due now"
    if seconds < 60:
        return f"in {_count(seconds, 'second')}"
    if seconds < 3600:
        return f"in {_count(round(seconds / 60), 'minute')}"
    return f"in {_count(round(seconds / 3600), 'hour')}"


def _format_days(days: int) -> str:
    if days > 0:
        return f"in {_count(days, 'day')}"
    if days == 0:
        return "today"
    return f"overdue by {_count(-days, 'day')}"


def _describe_next_review(card: Any, sched: Any) -> tuple[str | None, str]:
    """Return ``(next_review, description)`` for a card that was just answered.

    What ``card.due`` means depends on ``card.queue``: a unix timestamp for
    intraday learning and preview, an Anki day number for review and day
    learning. ``next_review`` is None when the card has no due date to report.
    """
    from anki.consts import (
        QUEUE_TYPE_DAY_LEARN_RELEARN,
        QUEUE_TYPE_LRN,
        QUEUE_TYPE_NEW,
        QUEUE_TYPE_PREVIEW,
        QUEUE_TYPE_REV,
        QUEUE_TYPE_SUSPENDED,
    )

    queue = card.queue
    if queue in (QUEUE_TYPE_LRN, QUEUE_TYPE_PREVIEW):
        # A timestamp already in the past (e.g. a preview ending in a
        # non-rescheduling filtered deck) means the card is due now.
        now = int(time.time())
        due = max(card.due, now)
        next_review = datetime.fromtimestamp(due).strftime("%Y-%m-%d %H:%M")
        return next_review, _format_seconds(due - now)
    if queue in (QUEUE_TYPE_REV, QUEUE_TYPE_DAY_LEARN_RELEARN):
        days = card.due - sched.today
        # day_cutoff is when the current Anki day ends, so the day before it is
        # "today" in Anki's calendar, whatever the rollover hour.
        anki_today = date.fromtimestamp(sched.day_cutoff) - timedelta(days=1)
        next_review = (anki_today + timedelta(days=days)).strftime("%Y-%m-%d")
        return next_review, _format_days(days)
    if queue == QUEUE_TYPE_SUSPENDED:
        return None, (
            "The card is suspended (Anki suspends a card that becomes a leech), "
            "so it has no next review until it is unsuspended."
        )
    if queue < 0:
        return None, "The card is buried, so it has no next review until it is unburied."
    if queue == QUEUE_TYPE_NEW:
        return None, "The card is back in the new-card queue."
    return None, "No next review date is available for this card."


@Tool(
    "rate_card",
    "Submit a rating for a card to update Anki's spaced repetition scheduling. "
    "Precondition: the answer must already have been revealed to the user via present_card(show_answer=true), "
    "and the user must have confirmed or modified your suggested rating. "
    "The rating is applied to the schedule immediately, so it is meant for a rating the user has confirmed after seeing the answer. "
    "A suspended or buried card is refused: unsuspend or unbury it first. "
    "Returns next_review date (absent when the card ends up suspended or new), new_interval (days for review cards), and card_type.",
    title="Rate Card",
    write=True,
)
def rate_card(
    card_id: Annotated[int, Field(description="Card to rate")],
    rating: Annotated[int, Field(description="Rating 1-4 (1=Again, 2=Hard, 3=Good, 4=Easy)")],
) -> dict[str, Any]:
    from anki.consts import (
        CARD_TYPE_REV,
        QUEUE_TYPE_MANUALLY_BURIED,
        QUEUE_TYPE_SIBLING_BURIED,
        QUEUE_TYPE_SUSPENDED,
    )
    from anki.scheduler.v3 import CardAnswer

    col = get_col()

    if not isinstance(rating, int) or rating < 1 or rating > 4:
        raise HandlerError(
            f"Invalid rating: {rating}. Must be 1-4 (1=Again, 2=Hard, 3=Good, 4=Easy)",
            hint="Rating must be an integer between 1 and 4",
        )

    if not isinstance(card_id, int) or card_id <= 0:
        raise HandlerError(
            f"card_id must be a positive integer, got: {card_id}",
            hint="Use get_due_cards or cards_stats to get valid card IDs (find_notes returns note IDs, not card IDs)",
        )

    try:
        card = col.get_card(card_id)
    except Exception:
        raise HandlerError(
            f"Card not found: {card_id}",
            hint="Verify the card ID is correct using get_due_cards or other card operations",
        )

    # grade_now would rate these too, silently moving them back into
    # learning/review, so refuse before anything is written.
    if card.queue == QUEUE_TYPE_SUSPENDED:
        raise HandlerError(
            f"Card {card_id} is suspended, so it was not rated",
            hint=(
                f"If the user wants to review it, unsuspend it first with "
                f"card_unsuspend(card_ids=[{card_id}]), then call rate_card again. "
                "If an earlier rate_card call suspended it as a leech, that rating is already recorded"
            ),
            card_id=card_id,
        )
    if card.queue in (QUEUE_TYPE_SIBLING_BURIED, QUEUE_TYPE_MANUALLY_BURIED):
        deck_name = col.decks.name_if_exists(card.did)
        hint = "Buried cards come back by themselves the next day."
        if deck_name is not None:
            hint += (
                " To rate it today, "
                f"unbury it first with card_unbury(deck_name=\"{deck_name}\"), which "
                "restores every buried card in that deck and its subdecks, then call rate_card again"
            )
        raise HandlerError(
            f"Card {card_id} is buried, so it was not rated",
            hint=hint,
            card_id=card_id,
            deck_name=deck_name,
        )

    rating_name = ease_name(rating)

    answer_rating = {
        1: CardAnswer.AGAIN,
        2: CardAnswer.HARD,
        3: CardAnswer.GOOD,
        4: CardAnswer.EASY,
    }[rating]
    # Private backend call: the public answer paths (sched.answerCard / answer_card)
    # refuse any card that is not at the top of the built study queue. This is what
    # the browser's "Grade Now" runs; it answers the card wherever it sits. Private
    # Anki API needs the maintainer's approval.
    col._backend.grade_now(card_ids=[card_id], rating=answer_rating)
    card.load()

    card_type_names = ["new", "learning", "review", "relearning"]
    card_type_name = card_type_names[card.type] if card.type < 4 else "unknown"

    result: dict[str, Any] = {
        "card_id": card_id,
        "rating": rating,
        "card_type": card_type_name,
    }

    if card.type == CARD_TYPE_REV:
        result["new_interval"] = card.ivl

    next_review, description = _describe_next_review(card, col.sched)
    if next_review is None:
        result["message"] = f"Card rated as '{rating_name}'. {description}"
    else:
        result["next_review"] = next_review
        result["message"] = (
            f"Card rated as '{rating_name}'. "
            f"Next review: {next_review} ({description})"
        )

    return result
