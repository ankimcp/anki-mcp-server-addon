"""Tests for gui_select_card while the Card Browser IS open.

Isolation: there is no tool that closes the Card Browser, so once a test here
calls gui_browse the Browser stays open for the rest of the server's life.
``TestGuiSelectCardBrowserClosed`` in test_gui_review_tools.py needs it closed,
so this file runs against the FILTERED server (port 3142), where no
browser-closed test runs, via ``make e2e-filtered-test`` -- the regular suite
(port 3141) never opens the Browser. Nothing in the filtered suite looks at the
Browser state; this file is listed last there anyway.

It self-skips unless pointed at port 3142, keyed on the server URL (like
test_gui_review_session.py), so it can never open the Browser on the regular
server and silently break the browser-closed tests.
"""
from __future__ import annotations

import json

import pytest

from .conftest import unique_id
from .helpers import SERVER_URL, call_tool


@pytest.fixture(autouse=True)
def _require_filtered_server():
    """Skip this whole file unless pointed at the filtered server (port 3142)."""
    if ":3142" not in SERVER_URL:
        pytest.skip(
            "these tests open the Card Browser, which cannot be closed again, so "
            "they only run on the filtered server (port 3142) where no "
            f"browser-closed test runs; MCP_SERVER_URL is currently {SERVER_URL!r}. "
            "Run via 'make e2e-filtered-test'."
        )


def _create_deck(deck_name: str) -> None:
    created = call_tool("create_deck", {"deck_name": deck_name})
    assert created.get("isError") is not True, f"Setup failed (create_deck): {created}"


def _make_note(deck_name: str, uid: str, label: str,
               model: str = "Basic") -> tuple[int, list[int]]:
    """Add a note to deck_name and return (note_id, card_ids)."""
    note = call_tool("add_note", {
        "deck_name": deck_name,
        "model_name": model,
        "fields": {"Front": f"{label} {uid}", "Back": f"A {label} {uid}"},
    })
    assert note.get("isError") is not True, f"Setup failed (add_note): {note}"
    info = call_tool("notes_info", {"notes": [note["note_id"]]})
    assert info.get("isError") is not True, f"Setup failed (notes_info): {info}"
    return note["note_id"], info["notes"][0]["cards"]


class TestGuiSelectCardBrowserOpen:
    """gui_select_card with the Card Browser opened by gui_browse."""

    def test_selects_card_present_in_browser_results(self):
        """A card matched by the browser's query is selected successfully."""
        uid = unique_id()
        deck_name = f"E2E::GuiSelOpen{uid}"
        _create_deck(deck_name)
        note_a, cards_a = _make_note(deck_name, uid, "A")
        note_b, cards_b = _make_note(deck_name, uid, "B")
        card_a, card_b = cards_a[0], cards_b[0]
        try:
            browse = call_tool("gui_browse", {"query": f'deck:"{deck_name}"'})
            assert browse.get("isError") is not True, browse
            assert set(browse["cardIds"]) == {card_a, card_b}

            result = call_tool("gui_select_card", {"card_id": card_b})

            assert result.get("isError") is not True, (
                f"gui_select_card failed with the browser open: {result}"
            )
            assert result["success"] is True
            assert result["selected"] is True
            assert result["browserOpen"] is True
            assert result["cardId"] == card_b
        finally:
            call_tool("delete_notes", {"notes": [note_a, note_b], "confirmDeletion": True})

    def test_selects_second_card_of_two_card_note(self):
        """The second card of a 'Basic (and reversed card)' note, both cards in
        the browser results, is selected successfully."""
        uid = unique_id()
        deck_name = f"E2E::GuiSelTwoCards{uid}"
        _create_deck(deck_name)
        note_id, cards = _make_note(deck_name, uid, "R", model="Basic (and reversed card)")
        try:
            assert len(cards) == 2, f"Setup: expected 2 cards, got {cards}"
            browse = call_tool("gui_browse", {"query": f'deck:"{deck_name}"'})
            assert browse.get("isError") is not True, browse
            assert set(browse["cardIds"]) == set(cards)

            result = call_tool("gui_select_card", {"card_id": cards[1]})

            assert result.get("isError") is not True, (
                f"selecting the second card of a two-card note failed: {result}"
            )
            assert result["selected"] is True
            assert result["browserOpen"] is True
            assert result["cardId"] == cards[1]
        finally:
            call_tool("delete_notes", {"notes": [note_id], "confirmDeletion": True})

    def test_card_outside_browser_results_is_structured_error(self):
        """A real card that is not in the current browser results gives the
        'not in the current browser results' error: it names the problem, points
        at gui_browse, and echoes the card id."""
        uid = unique_id()
        deck_name = f"E2E::GuiSelOut{uid}"
        _create_deck(deck_name)
        note_a, cards_a = _make_note(deck_name, uid, "A")
        note_b, cards_b = _make_note(deck_name, uid, "B")
        card_a, card_b = cards_a[0], cards_b[0]
        try:
            browse = call_tool("gui_browse", {"query": f"cid:{card_a}"})
            assert browse.get("isError") is not True, browse
            assert browse["cardIds"] == [card_a]

            result = call_tool("gui_select_card", {"card_id": card_b})

            assert result.get("isError") is True, result
            text = json.dumps(result).lower()
            assert "not supported" not in text, (
                f"Got the bogus 'not supported' error instead of a real one: {result}"
            )
            assert "browser" in text and "results" in text, result
            assert "gui_browse" in text, f"hint should point to gui_browse: {result}"
            assert str(card_b) in text, f"card id should be echoed: {result}"
        finally:
            call_tool("delete_notes", {"notes": [note_a, note_b], "confirmDeletion": True})
