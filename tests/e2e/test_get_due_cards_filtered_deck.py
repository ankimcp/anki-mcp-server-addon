"""get_due_cards ``due`` for a due card that sits in a filtered deck.

The raw ``due`` of a filtered card is a negative placeholder; get_due_cards must
report the same value the card had at home. Covers a learning card (its due is a
unix timestamp, so Anki overwrites it with the placeholder while filtered) and a
new card; get_due_cards returns both at home and in a rescheduling filtered deck.
A review card due today is deliberately not used: in a fresh collection "today"
is day 0, Anki only overwrites a due > 0, so such a card would pass without the fix.
"""
from __future__ import annotations

import pytest

from ._filtered_deck_support import make_learning_card, ok, present, pull_into_filtered_deck
from .conftest import unique_id
from .helpers import call_tool, create_basic_card, delete_filtered_deck, delete_notes_of_cards


class TestGetDueCardsFilteredDeck:
    @pytest.mark.parametrize("kind", ["learning", "new"])
    def test_due_card_reports_same_due_in_filtered_deck(self, kind):
        uid = unique_id()
        home = f"E2E::DueFiltHome{uid}"
        fd_name = f"E2E::DueFilt{uid}"
        card_id = create_basic_card(uid, home)
        fd_id = None
        try:
            if kind == "learning":
                make_learning_card(card_id)

            at_home = ok(call_tool("get_due_cards", {"deck_name": home}), "get_due_cards home")
            assert [c["cardId"] for c in at_home["cards"]] == [card_id], at_home
            home_due = at_home["cards"][0]["due"]
            assert home_due == present(card_id)["due"], (at_home, present(card_id))

            fd_id = pull_into_filtered_deck(card_id, fd_name)

            in_filtered = ok(call_tool("get_due_cards", {"deck_name": fd_name}), "get_due_cards filtered")
            assert [c["cardId"] for c in in_filtered["cards"]] == [card_id], in_filtered
            card = in_filtered["cards"][0]
            assert card["filteredDeckName"] == fd_name, card
            assert card["due"] == home_due, (
                f"due changed when pulled into a filtered deck: "
                f"before={home_due} while filtered={card['due']}"
            )
            assert card["due"] >= 0, f"placeholder due leaked: {card['due']}"
        finally:
            if fd_id is not None:
                delete_filtered_deck(fd_id)
            delete_notes_of_cards([card_id])
