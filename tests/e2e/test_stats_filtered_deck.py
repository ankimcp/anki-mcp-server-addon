"""Stats resources for cards sitting in a filtered deck.

Nothing about the collection changes except where the card sits, so the forecast
and the cards-by-state counts must be identical before and after. Each test reads
the resource, changes only the filtered-deck membership, and reads it again.
"""
from __future__ import annotations

import pytest

from ._filtered_deck_support import (
    make_learning_card,
    make_review_card_due_in,
    pull_into_filtered_deck,
)
from .conftest import unique_id
from .helpers import create_basic_card, delete_filtered_deck, delete_notes_of_cards, read_resource


def _forecast() -> dict:
    data = read_resource("anki://stats/forecast")
    data.pop("generated_at", None)
    return data


def _states() -> dict:
    return read_resource("anki://stats/collection")["cards_by_state"]


class TestStatsForecastFilteredDeck:
    def test_review_card_in_filtered_deck_still_in_forecast(self):
        uid = unique_id()
        card_id = create_basic_card(uid, f"E2E::StatsFcHome{uid}")
        fd_id = None
        try:
            make_review_card_due_in(card_id, "5")
            before = _forecast()
            assert before["forecast"][4]["due"] >= 1, f"setup: card not forecast on day 5: {before}"

            fd_id = pull_into_filtered_deck(card_id, f"E2E::StatsFc{uid}")
            after = _forecast()

            assert after == before, (
                f"forecast changed when a review card was pulled into a filtered deck: "
                f"day 5 before={before['forecast'][4]} while filtered={after['forecast'][4]}, "
                f"total_due before={before['total_due']} while filtered={after['total_due']}"
            )
        finally:
            if fd_id is not None:
                delete_filtered_deck(fd_id)
            delete_notes_of_cards([card_id])


class TestStatsCardsByStateFilteredDeck:
    @pytest.mark.parametrize("kind", ["new", "learning"])
    def test_non_rescheduling_filtered_deck_keeps_card_state(self, kind):
        uid = unique_id()
        card_id = create_basic_card(uid, f"E2E::StatsStHome{uid}")
        fd_id = None
        try:
            if kind == "learning":
                make_learning_card(card_id)
            before = _states()

            fd_id = pull_into_filtered_deck(card_id, f"E2E::StatsSt{uid}", reschedule=False)
            after = _states()

            assert after == before, (
                f"cards_by_state changed when a {kind} card was pulled into a "
                f"non-rescheduling filtered deck: before={before} while filtered={after}"
            )
        finally:
            if fd_id is not None:
                delete_filtered_deck(fd_id)
            delete_notes_of_cards([card_id])
