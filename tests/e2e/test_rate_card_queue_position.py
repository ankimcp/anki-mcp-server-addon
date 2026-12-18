"""rate_card when the card is not at the top of the built study queue.

Behaviour is decided: rate_card rates ANY card, wherever it sits in the queue
(it uses the backend's grade-now call, not the queue-bound answer path that
fails with "not at top of queue"). These tests pin that down: the rating must
succeed, must actually change the card, and must leave the study queue usable.
"""
from __future__ import annotations

import json

from .conftest import unique_id
from .helpers import call_tool


def _add_cards(deck_name: str, uid: str, count: int) -> tuple[list[int], list[int]]:
    """Create deck with *count* Basic notes; return (note_ids, card_ids)."""
    deck = call_tool("create_deck", {"deck_name": deck_name})
    assert deck.get("isError") is not True, f"Setup failed (create_deck): {deck}"
    note_ids, card_ids = [], []
    for i in range(count):
        note = call_tool("add_note", {
            "deck_name": deck_name,
            "model_name": "Basic",
            "fields": {"Front": f"Q{i} {uid}", "Back": f"A{i} {uid}"},
        })
        assert note.get("isError") is not True, f"Setup failed (add_note): {note}"
        note_ids.append(note["note_id"])
        info = call_tool("notes_info", {"notes": [note["note_id"]]})
        assert info.get("isError") is not True, f"Setup failed (notes_info): {info}"
        card_ids.append(info["notes"][0]["cards"][0])
    return note_ids, card_ids


def _cleanup(note_ids: list[int]) -> None:
    call_tool("delete_notes", {"notes": note_ids, "confirmDeletion": True})


def _stats_by_card(deck_name: str) -> dict[int, dict]:
    stats = call_tool("cards_stats", {"deck": deck_name})
    assert stats.get("isError") is not True, stats
    return {c["cid"]: c for c in stats["cards"]}


class TestRateCardQueuePosition:
    """Rating a card other than the one at the top of the queue."""

    def test_rate_card_not_first_in_queue(self):
        """get_due_cards builds the queue and returns one card; rating a
        different new card of the deck must succeed and take effect, and the
        queue must stay usable afterwards."""
        uid = unique_id()
        deck_name = f"E2E::RateQueue{uid}"
        note_ids, card_ids = _add_cards(deck_name, uid, 3)
        try:
            due = call_tool("get_due_cards", {"deck_name": deck_name})
            assert due.get("isError") is not True, due
            first = due["cards"][0]["cardId"]
            other = next(c for c in card_ids if c != first)
            assert _stats_by_card(deck_name)[other]["type"] == 0  # new

            result = call_tool("rate_card", {"card_id": other, "rating": 3})

            assert result.get("isError") is not True, (
                f"rate_card on a non-top card failed: {json.dumps(result)}"
            )
            assert result["card_id"] == other
            # The rating took effect: the card left the new state...
            assert result["card_type"] == "learning", result
            stats = _stats_by_card(deck_name)
            assert stats[other]["type"] == 1, stats[other]
            # ...and only that card was touched.
            assert stats[first]["type"] == 0, stats[first]

            # Queue integrity: the next card handed out can be rated too.
            nxt = call_tool("get_due_cards", {"deck_name": deck_name})
            assert nxt.get("isError") is not True, nxt
            next_id = nxt["cards"][0]["cardId"]
            assert next_id in card_ids, nxt
            again = call_tool("rate_card", {"card_id": next_id, "rating": 3})
            assert again.get("isError") is not True, (
                f"rating the card get_due_cards returned after an out-of-order "
                f"rating failed: {json.dumps(again)}"
            )
            assert again["card_id"] == next_id
        finally:
            _cleanup(note_ids)

    def test_rate_pushed_forward_review_card_after_queue_built(self):
        """A review card whose due date was pushed forward before get_due_cards
        builds the queue is not in that queue; rating it must succeed and
        reschedule it."""
        uid = unique_id()
        deck_name = f"E2E::RateQueueRev{uid}"
        note_ids, card_ids = _add_cards(deck_name, uid, 2)
        try:
            pushed = call_tool("card_set_due_date", {"card_ids": [card_ids[0]], "days": "5"})
            assert pushed.get("isError") is not True, pushed
            due = call_tool("get_due_cards", {"deck_name": deck_name})
            assert due.get("isError") is not True, due
            before = _stats_by_card(deck_name)[card_ids[0]]
            assert before["type"] == 2, before  # review
            assert before["dueToday"] is False, before

            result = call_tool("rate_card", {"card_id": card_ids[0], "rating": 3})

            assert result.get("isError") is not True, (
                f"rate_card on a pushed-forward review card failed: {json.dumps(result)}"
            )
            assert result["card_type"] == "review", result
            assert result["new_interval"] >= 1, result
            after = _stats_by_card(deck_name)[card_ids[0]]
            assert after["type"] == 2, after
            assert after["ivl"] == result["new_interval"], (before, after, result)
        finally:
            _cleanup(note_ids)
