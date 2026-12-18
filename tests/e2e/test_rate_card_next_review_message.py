"""rate_card 'next review' message for non-review cards.

For new/learning/relearning cards card.ivl is not a count of seconds, so the
message used to read "(in 0 seconds)" or print days as seconds.

Assertions are on structure and meaning: the stated delay is parsed out of the
message (singular or plural unit) and checked against the scheduler's step, and
``next_review`` is only used for its SHAPE. Its value is formatted in the Anki
container's local timezone, so it cannot be compared with the test host's clock.

Day rollover: a learning step answered shortly before Anki's day rollover
(04:00 local in the container) lands after it and Anki turns the card into a
day-learning card, so the stated delay is in days and ``next_review`` has no
time of day. That is correct behaviour that happens in a short window every
day; the tests accept it deliberately (see ``_assert_step_delay``) instead of
failing at random.
"""
from __future__ import annotations

import re

from .conftest import unique_id
from .helpers import call_tool, create_basic_card, delete_notes_of_cards

_DELAY_RE = re.compile(r"\(in (\d+) (second|minute|hour|day)s?\)")
_UNIT_SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}
_DAY = 86400


def _stated_delay_seconds(message: str) -> int | None:
    m = _DELAY_RE.search(message)
    return int(m.group(1)) * _UNIT_SECONDS[m.group(2)] if m else None


def _assert_step_delay(result: dict, low: int, high: int) -> None:
    """Assert the message states a delay in [low, high] seconds.

    Also accepted: a day-learning result (``next_review`` is a bare date and the
    delay is 1+ days), which is what a step answered just before the day
    rollover turns into.
    """
    message = result["message"]
    assert "in 0 seconds" not in message, message
    assert isinstance(result.get("next_review"), str), result
    delay = _stated_delay_seconds(message)
    assert delay is not None, message

    has_time_of_day = bool(re.search(r"\d{2}:\d{2}$", result["next_review"]))
    if not has_time_of_day:
        assert delay >= _DAY, (
            f"day-learning result must state at least a day: {result}"
        )
        return
    assert low <= delay <= high, message


class TestRateCardNextReviewMessage:
    """Message wording for learning / relearning cards."""

    def test_new_card_rated_again_states_first_learning_step(self):
        """Again on a new card puts it on the FIRST learning step (default 1
        minute, plus up to 25% fuzz = about 60-74 s), which gives a tight bound.
        Good would move it to the second step (10 minutes + fuzz, 600-749 s)."""
        uid = unique_id()
        card_id = create_basic_card(uid, f"E2E::RateMsgNew{uid}")
        try:
            result = call_tool("rate_card", {"card_id": card_id, "rating": 1})

            assert result.get("isError") is not True, result
            assert result["card_type"] == "learning", result
            _assert_step_delay(result, 45, 150)
        finally:
            delete_notes_of_cards([card_id])

    def test_lapsed_review_card_message_uses_relearn_step_not_days(self):
        """A review card rated Again relearns (default step 10 minutes); its
        interval in days must not be printed as seconds."""
        uid = unique_id()
        deck_name = f"E2E::RateMsgRelearn{uid}"
        card_id = create_basic_card(uid, deck_name)
        try:
            pushed = call_tool("card_set_due_date", {"card_ids": [card_id], "days": "0"})
            assert pushed.get("isError") is not True, pushed
            due = call_tool("get_due_cards", {"deck_name": deck_name})
            assert due["cards"][0]["cardId"] == card_id, due

            result = call_tool("rate_card", {"card_id": card_id, "rating": 1})

            assert result.get("isError") is not True, result
            assert result["card_type"] == "relearning", result
            # "1 seconds" (ivl in days printed as seconds) is the old bug.
            _assert_step_delay(result, 300, 1800)
        finally:
            delete_notes_of_cards([card_id])
