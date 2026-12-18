"""get_card_memory_state for a card sitting in a filtered deck.

Needs FSRS enabled, which no tool can switch on (set_fsrs_params only edits
preset parameters), and the Docker profile starts with FSRS off. In that case the
test skips with the reason below instead of faking anything. It therefore only
runs where FSRS is enabled; tests/unit/test_card_memory_state_filtered_deck.py
covers the same logic in CI.
"""
from __future__ import annotations

import pytest

from ._filtered_deck_support import ok, pull_into_filtered_deck
from .conftest import unique_id
from .helpers import call_tool, create_basic_card, delete_filtered_deck, delete_notes_of_cards

FSRS_OFF_REASON = (
    "FSRS is not enabled in the Docker profile and no MCP tool can enable it "
    "(set_fsrs_params only edits preset parameters), so get_card_memory_state "
    "cannot be exercised end to end"
)


def _state(card_id: int) -> dict:
    result = call_tool("get_card_memory_state", {"card_ids": [card_id]})
    if result.get("isError") is True and "FSRS is not enabled" in str(result):
        pytest.skip(FSRS_OFF_REASON)
    assert result.get("isError") is not True, result
    assert result["total"] == 1, result
    return result["cards"][0]


class TestCardMemoryStateFilteredDeck:
    def test_review_card_state_unchanged_in_filtered_deck(self):
        uid = unique_id()
        card_id = create_basic_card(uid, f"E2E::MemFiltHome{uid}")
        fd_id = None
        try:
            # Skips here when FSRS is off, before any rating happens.
            _state(card_id)
            # Rating a new card Easy gives a review card with an FSRS memory
            # state (card_set_due_date would leave it without one).
            ok(call_tool("rate_card", {"card_id": card_id, "rating": 4}), "rate_card")
            before = _state(card_id)
            assert "elapsed_days" in before and "retrievability" in before, (
                "card has no FSRS memory state, nothing to compare", before
            )

            fd_id = pull_into_filtered_deck(card_id, f"E2E::MemFilt{uid}")
            during = _state(card_id)

            for key in ("due", "queue", "type", "interval", "reps", "lapses"):
                assert during[key] == before[key], (key, before, during)
            assert during.get("elapsed_days") == before.get("elapsed_days"), (before, during)
            assert ("retrievability" in during) == ("retrievability" in before), (before, during)
            if "retrievability" in before:
                assert during["retrievability"] == pytest.approx(
                    before["retrievability"], abs=1e-4
                ), (before, during)
        finally:
            if fd_id is not None:
                delete_filtered_deck(fd_id)
            delete_notes_of_cards([card_id])
