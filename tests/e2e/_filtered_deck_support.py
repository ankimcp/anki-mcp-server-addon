"""Shared setup for the "card sitting in a filtered deck" E2E tests.

While a card is in a filtered deck Anki keeps its real due value in ``odue``,
overwrites ``due`` with a placeholder position (from -100000) and, for a deck
that does not reschedule, forces the queue to 2. The tests built on this module
compare what a tool reports for a card at home with what it reports once the
card has been pulled in, so they don't depend on how ``due`` is encoded.
"""
from __future__ import annotations

from .helpers import call_tool, delete_filtered_deck


def ok(result: dict, what: str) -> dict:
    """Assert a setup call did not fail; return it."""
    assert result.get("isError") is not True, f"Setup failed ({what}): {result}"
    return result


def make_review_card_due_in(card_id: int, days: str) -> None:
    ok(call_tool("card_set_due_date", {"card_ids": [card_id], "days": days}), "card_set_due_date")


def make_learning_card(card_id: int) -> None:
    """Rate a new card Again so it lands in the learning queue."""
    result = ok(call_tool("rate_card", {"card_id": card_id, "rating": 1}), "rate_card")
    assert result["card_type"] == "learning", result


def pull_into_filtered_deck(card_id: int, name: str, reschedule: bool = True) -> int:
    """Create a filtered deck matching only ``card_id``; return its deck id."""
    fd = ok(call_tool("filtered_deck_upsert", {
        "name": name,
        "search_terms": [{"search": f"cid:{card_id}", "limit": 100, "order": "random"}],
        "reschedule": reschedule,
    }), "filtered_deck_upsert")
    fd_id = fd["deck_id"]
    if fd["card_count"] != 1:
        delete_filtered_deck(fd_id)
        raise AssertionError(f"filtered deck did not pull exactly the card: {fd}")
    return fd_id


def present(card_id: int) -> dict:
    result = ok(call_tool("present_card", {"card_id": card_id}), "present_card")
    return result["card"]
