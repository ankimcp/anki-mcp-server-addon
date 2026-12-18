"""cards_stats dueToday for cards sitting in a filtered deck.

While a card is filtered its ``due`` is a negative preview position and the real
due day is in ``odue``; dueToday must follow the real one. Both directions are
covered so a blanket "filtered => not due" (or "filtered => due") is caught.
"""
from __future__ import annotations

from .conftest import unique_id
from .helpers import call_tool, create_basic_card, delete_filtered_deck, delete_notes_of_cards


def _due_today_in_filtered_deck(days: str) -> tuple[dict, dict]:
    """Make a review card due in ``days``, pull it into a filtered deck.

    Returns ``(card record at home, card record in the filtered deck)``.
    """
    uid = unique_id()
    home = f"E2E::StatsFiltHome{uid}"
    fd_name = f"E2E::StatsFilt{uid}"
    card_id = create_basic_card(uid, home)
    fd_id = None
    try:
        pushed = call_tool("card_set_due_date", {"card_ids": [card_id], "days": days})
        assert pushed.get("isError") is not True, pushed

        before = call_tool("cards_stats", {"deck": home})
        assert before.get("isError") is not True, before
        at_home = next(c for c in before["cards"] if c["cid"] == card_id)
        assert at_home["queue"] == 2, at_home

        fd = call_tool("filtered_deck_upsert", {
            "name": fd_name,
            "search_terms": [{"search": f"cid:{card_id}", "limit": 100, "order": "random"}],
        })
        assert fd.get("isError") is not True, fd
        fd_id = fd["deck_id"]
        assert fd["card_count"] == 1, fd

        after = call_tool("cards_stats", {"deck": fd_name})
        assert after.get("isError") is not True, after
        in_filtered = next(c for c in after["cards"] if c["cid"] == card_id)
        return at_home, in_filtered
    finally:
        if fd_id is not None:
            delete_filtered_deck(fd_id)
        delete_notes_of_cards([card_id])


class TestCardsStatsFilteredDeck:
    def test_future_review_card_in_filtered_deck_not_due_today(self):
        at_home, card = _due_today_in_filtered_deck("5")
        assert at_home["dueToday"] is False, at_home
        assert card["dueToday"] is False, (
            f"card due in 5 days reports dueToday=True in a filtered deck: {card}"
        )

    def test_due_today_review_card_in_filtered_deck_is_due_today(self):
        at_home, card = _due_today_in_filtered_deck("0")
        assert at_home["dueToday"] is True, at_home
        assert card["dueToday"] is True, (
            f"card due today reports dueToday=False in a filtered deck: {card}"
        )
