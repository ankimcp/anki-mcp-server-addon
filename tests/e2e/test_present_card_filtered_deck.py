"""present_card schedule fields for a card sitting in a filtered deck.

While filtered, the card's raw ``due`` is a negative placeholder position and the
real one is in ``odue``; present_card must keep reporting the value the card had
before it was pulled in.
"""
from __future__ import annotations

from ._filtered_deck_support import make_review_card_due_in, present, pull_into_filtered_deck
from .conftest import unique_id
from .helpers import create_basic_card, delete_filtered_deck, delete_notes_of_cards

_SCHEDULE_KEYS = ("due", "interval", "ease_factor", "reviews", "lapses")


def _before_and_while_filtered(*, review_days: str | None) -> tuple[dict, dict]:
    uid = unique_id()
    home = f"E2E::PresentFiltHome{uid}"
    card_id = create_basic_card(uid, home)
    fd_id = None
    try:
        if review_days is not None:
            make_review_card_due_in(card_id, review_days)
        before = present(card_id)
        assert before["filtered_deck_name"] is None, before

        fd_id = pull_into_filtered_deck(card_id, f"E2E::PresentFilt{uid}")
        during = present(card_id)
        assert during["filtered_deck_name"] is not None, during
        return before, during
    finally:
        if fd_id is not None:
            delete_filtered_deck(fd_id)
        delete_notes_of_cards([card_id])


def _assert_due_kept(before: dict, during: dict) -> None:
    assert during["due"] == before["due"], (
        f"due changed when pulled into a filtered deck: "
        f"before={before['due']} while filtered={during['due']}"
    )
    assert during["due"] >= 0, f"placeholder due leaked: {during['due']}"
    for key in _SCHEDULE_KEYS:
        assert during[key] == before[key], (key, before, during)


class TestPresentCardFilteredDeck:
    def test_review_card_due_unchanged_in_filtered_deck(self):
        _assert_due_kept(*_before_and_while_filtered(review_days="5"))

    def test_new_card_due_unchanged_in_filtered_deck(self):
        _assert_due_kept(*_before_and_while_filtered(review_days=None))
