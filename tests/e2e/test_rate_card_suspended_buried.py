"""rate_card must refuse a suspended or buried card and change nothing.

Decided behaviour: a suspended (queue -1) or buried (queue -2 sibling, -3 user)
card is not in the study queue, so rating it is a mistake the caller should be
told about. rate_card raises a structured error that names the state and points
to the tool that fixes it (card_unsuspend / card_unbury). It must not rate the
card: Anki's grade-now call would otherwise silently un-suspend / un-bury it and
write a review entry.

"Nothing changed" is checked through cards_stats (queue, type, ivl, dueToday)
and through the review log, via the ``rated:1`` search (answers today).

Assertions are on meaning, not exact sentences.

Regular suite only (port 3141): card_bury / card_unbury are disabled in the
filtered suite.
"""
from __future__ import annotations

import json

import pytest

from .conftest import unique_id
from .helpers import call_tool, create_basic_card, delete_notes_of_cards

QUEUE_NEW = 0
QUEUE_SUSPENDED = -1
QUEUE_SIBLING_BURIED = -2
QUEUE_USER_BURIED = -3

TYPE_NEW = 0
TYPE_LEARNING = 1
TYPE_REVIEW = 2


def _ok(result: dict, what: str) -> dict:
    assert result.get("isError") is not True, f"Setup failed ({what}): {result}"
    return result


def _stats(deck_name: str, card_id: int) -> dict:
    stats = _ok(call_tool("cards_stats", {"deck": deck_name}), "cards_stats")
    by_cid = {c["cid"]: c for c in stats["cards"]}
    assert card_id in by_cid, f"card {card_id} not in cards_stats of {deck_name}: {stats}"
    return by_cid[card_id]


def _state(deck_name: str, card_id: int) -> dict:
    """The scheduling fields cards_stats exposes, minus noise."""
    c = _stats(deck_name, card_id)
    return {k: c[k] for k in ("type", "queue", "ivl", "dueToday")}


def _answers_today(card_id: int) -> int:
    """1 if the card has a review-log entry from today, else 0 (``rated:1``)."""
    found = _ok(call_tool("find_notes", {"query": f"cid:{card_id} rated:1"}), "find_notes")
    return len(found.get("noteIds") or [])


def _make_review_card(deck_name: str, uid: str) -> int:
    card_id = create_basic_card(uid, deck_name)
    _ok(call_tool("card_set_due_date", {"card_ids": [card_id], "days": "0"}), "card_set_due_date")
    state = _state(deck_name, card_id)
    assert state["type"] == TYPE_REVIEW, f"setup: expected a review card, got {state}"
    return card_id


def _suspend(card_id: int) -> None:
    _ok(call_tool("card_suspend", {"card_ids": [card_id]}), "card_suspend")


def _bury(card_id: int) -> None:
    _ok(call_tool("card_bury", {"card_ids": [card_id]}), "card_bury")


def _error_text(result: dict) -> str:
    return json.dumps(result).lower()


def _cleanup(card_ids: list[int]) -> None:
    try:
        call_tool("card_unsuspend", {"card_ids": card_ids})
    except Exception as e:
        print(f"cleanup: card_unsuspend failed: {e}")
    delete_notes_of_cards(card_ids)


class TestRateCardRefusesSuspendedAndBuried:
    """rate_card on a suspended / buried card: refused, nothing changes."""

    def test_suspended_review_card_is_refused(self):
        uid = unique_id()
        deck_name = f"E2E::RateSuspRev{uid}"
        card_id = _make_review_card(deck_name, uid)
        try:
            _suspend(card_id)
            before = _state(deck_name, card_id)
            assert before["queue"] == QUEUE_SUSPENDED, before
            assert before["type"] == TYPE_REVIEW, before
            assert _answers_today(card_id) == 0

            result = call_tool("rate_card", {"card_id": card_id, "rating": 3})

            assert result.get("isError") is True, (
                f"rate_card rated a suspended card instead of refusing: {json.dumps(result)}"
            )
            text = _error_text(result)
            assert "suspend" in text, text
            assert "card_unsuspend" in text, text
            assert _state(deck_name, card_id) == before
            assert _answers_today(card_id) == 0, "a review entry was written"
        finally:
            _cleanup([card_id])

    def test_suspended_new_card_is_refused(self):
        uid = unique_id()
        deck_name = f"E2E::RateSuspNew{uid}"
        card_id = create_basic_card(uid, deck_name)
        try:
            _suspend(card_id)
            before = _state(deck_name, card_id)
            assert before["queue"] == QUEUE_SUSPENDED, before
            assert before["type"] == TYPE_NEW, before

            result = call_tool("rate_card", {"card_id": card_id, "rating": 3})

            assert result.get("isError") is True, (
                f"rate_card rated a suspended card instead of refusing: {json.dumps(result)}"
            )
            text = _error_text(result)
            assert "suspend" in text, text
            assert "card_unsuspend" in text, text
            assert _state(deck_name, card_id) == before
            assert _answers_today(card_id) == 0, "a review entry was written"
        finally:
            _cleanup([card_id])

    def test_buried_card_is_refused(self):
        uid = unique_id()
        deck_name = f"E2E::RateBuried{uid}"
        card_id = create_basic_card(uid, deck_name)
        try:
            _bury(card_id)
            before = _state(deck_name, card_id)
            assert before["queue"] == QUEUE_USER_BURIED, before
            assert before["type"] == TYPE_NEW, before

            result = call_tool("rate_card", {"card_id": card_id, "rating": 3})

            assert result.get("isError") is True, (
                f"rate_card rated a buried card instead of refusing: {json.dumps(result)}"
            )
            text = _error_text(result)
            assert "buried" in text, text
            assert "card_unbury" in text, text
            assert _state(deck_name, card_id) == before
            assert _answers_today(card_id) == 0, "a review entry was written"
        finally:
            _cleanup([card_id])

    def test_buried_review_card_is_refused(self):
        uid = unique_id()
        deck_name = f"E2E::RateBuriedRev{uid}"
        card_id = _make_review_card(deck_name, uid)
        try:
            _bury(card_id)
            before = _state(deck_name, card_id)
            assert before["queue"] == QUEUE_USER_BURIED, before
            assert before["type"] == TYPE_REVIEW, before

            result = call_tool("rate_card", {"card_id": card_id, "rating": 3})

            assert result.get("isError") is True, (
                f"rate_card rated a buried card instead of refusing: {json.dumps(result)}"
            )
            assert "card_unbury" in _error_text(result)
            assert _state(deck_name, card_id) == before
            assert _answers_today(card_id) == 0, "a review entry was written"
        finally:
            _cleanup([card_id])

    def test_sibling_buried_card_is_refused(self):
        """Needs a two-card note whose sibling gets buried (queue -2). Anki only
        does that when the deck's bury-siblings options are on, and no tool can
        change deck options, so this depends on the profile's defaults. Skipped
        (not faked) when the state cannot be reached."""
        uid = unique_id()
        deck_name = f"E2E::RateSibling{uid}"
        _ok(call_tool("create_deck", {"deck_name": deck_name}), "create_deck")
        note = _ok(call_tool("add_note", {
            "deck_name": deck_name,
            "model_name": "Basic (and reversed card)",
            "fields": {"Front": f"Q {uid}", "Back": f"A {uid}"},
        }), "add_note")
        info = _ok(call_tool("notes_info", {"notes": [note["note_id"]]}), "notes_info")
        card_ids = info["notes"][0]["cards"]
        assert len(card_ids) == 2, f"setup: expected 2 cards, got {card_ids}"
        try:
            first, sibling = card_ids
            _ok(call_tool("rate_card", {"card_id": first, "rating": 3}), "rate_card (first card)")
            if _state(deck_name, sibling)["queue"] != QUEUE_SIBLING_BURIED:
                # Also try the queue-driven path, which is what applies burying.
                call_tool("get_due_cards", {"deck_name": deck_name})
            before = _state(deck_name, sibling)
            if before["queue"] != QUEUE_SIBLING_BURIED:
                pytest.skip(
                    "cannot construct a sibling-buried card: deck options do not bury "
                    f"siblings in this profile (sibling state {before})"
                )

            result = call_tool("rate_card", {"card_id": sibling, "rating": 3})

            assert result.get("isError") is True, (
                f"rate_card rated a sibling-buried card instead of refusing: {json.dumps(result)}"
            )
            assert "buried" in _error_text(result)
            assert _state(deck_name, sibling) == before
        finally:
            _cleanup(card_ids)


class TestRateCardRecoveryAndControl:
    """The refusal must not be too broad: the normal paths keep working."""

    def test_rating_succeeds_after_unsuspend(self):
        uid = unique_id()
        deck_name = f"E2E::RateUnsusp{uid}"
        card_id = create_basic_card(uid, deck_name)
        try:
            _suspend(card_id)
            _ok(call_tool("card_unsuspend", {"card_ids": [card_id]}), "card_unsuspend")
            before = _state(deck_name, card_id)
            assert before["queue"] >= 0, before
            assert before["type"] == TYPE_NEW, before

            result = call_tool("rate_card", {"card_id": card_id, "rating": 3})

            assert result.get("isError") is not True, json.dumps(result)
            assert result["card_id"] == card_id
            assert result["card_type"] == "learning", result
            after = _state(deck_name, card_id)
            assert after["type"] == TYPE_LEARNING, after
            assert after["queue"] >= 0, after
            assert _answers_today(card_id) == 1
        finally:
            _cleanup([card_id])

    def test_rating_succeeds_after_unbury(self):
        uid = unique_id()
        deck_name = f"E2E::RateUnbury{uid}"
        card_id = create_basic_card(uid, deck_name)
        try:
            _bury(card_id)
            _ok(call_tool("card_unbury", {"deck_name": deck_name}), "card_unbury")
            before = _state(deck_name, card_id)
            assert before["queue"] >= 0, before
            assert before["type"] == TYPE_NEW, before

            result = call_tool("rate_card", {"card_id": card_id, "rating": 3})

            assert result.get("isError") is not True, json.dumps(result)
            assert result["card_id"] == card_id
            assert result["card_type"] == "learning", result
            after = _state(deck_name, card_id)
            assert after["type"] == TYPE_LEARNING, after
            assert _answers_today(card_id) == 1
        finally:
            _cleanup([card_id])

    def test_rating_succeeds_for_review_card_after_unsuspend(self):
        uid = unique_id()
        deck_name = f"E2E::RateUnsuspRev{uid}"
        card_id = _make_review_card(deck_name, uid)
        try:
            _suspend(card_id)
            _ok(call_tool("card_unsuspend", {"card_ids": [card_id]}), "card_unsuspend")
            before = _state(deck_name, card_id)

            result = call_tool("rate_card", {"card_id": card_id, "rating": 3})

            assert result.get("isError") is not True, json.dumps(result)
            assert result["card_type"] == "review", result
            after = _state(deck_name, card_id)
            assert after["ivl"] == result["new_interval"], (before, after, result)
            assert after["ivl"] > before["ivl"], (before, after)
            assert _answers_today(card_id) == 1
        finally:
            _cleanup([card_id])

    def test_normal_card_is_rated(self):
        """Control: a card that is neither suspended nor buried."""
        uid = unique_id()
        deck_name = f"E2E::RateControl{uid}"
        card_id = create_basic_card(uid, deck_name)
        try:
            before = _state(deck_name, card_id)
            assert before["queue"] == QUEUE_NEW, before

            result = call_tool("rate_card", {"card_id": card_id, "rating": 3})

            assert result.get("isError") is not True, json.dumps(result)
            assert result["card_id"] == card_id
            assert result["card_type"] == "learning", result
            assert _state(deck_name, card_id)["type"] == TYPE_LEARNING
            assert _answers_today(card_id) == 1
        finally:
            _cleanup([card_id])
