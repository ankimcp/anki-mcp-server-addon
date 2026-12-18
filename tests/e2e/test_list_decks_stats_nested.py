"""list_decks include_stats summary must not double-count nested decks.

Anki's per-deck counts already include subdecks, so summing every deck's count
counts a child once for itself and once for each ancestor. The tree built here
(a card directly in the parent, one child with its own subdeck) also rules out
the opposite mistake of summing leaf decks only, which would miss every card
that sits in a non-leaf deck.

The parent deck is deliberately top-level and NOT under ``E2E::``: a shared
ancestor's daily new-card limit (shared with every other test's cards) would
cap the new-count delta and make the assertions depend on what ran before.
"""
from __future__ import annotations

from .conftest import unique_id
from .helpers import call_tool


def _list_decks_with_stats() -> dict:
    result = call_tool("list_decks", {"include_stats": True})
    assert result.get("isError") is not True, result
    return result


def _build_tree(uid: str) -> tuple[dict[str, int], dict[str, list[int]], list[int]]:
    """Create ``P`` (1 card), ``P::A`` (2), ``P::B`` (1), ``P::B::Deep`` (2).

    Returns ``(counts, card_ids_by_deck, note_ids)``, keyed by deck name.
    """
    parent = f"ListStatsNest{uid}"
    layout = {parent: 1, f"{parent}::A": 2, f"{parent}::B": 1, f"{parent}::B::Deep": 2}
    cards: dict[str, list[int]] = {}
    note_ids: list[int] = []
    try:
        for deck, n in layout.items():
            created = call_tool("create_deck", {"deck_name": deck})
            assert created.get("isError") is not True, f"Setup failed (create_deck): {created}"
            cards[deck] = []
            for i in range(n):
                note = call_tool("add_note", {
                    "deck_name": deck,
                    "model_name": "Basic",
                    "fields": {"Front": f"Q{i} {deck} {uid}", "Back": f"A{i} {uid}"},
                })
                assert note.get("isError") is not True, f"Setup failed (add_note): {note}"
                note_ids.append(note["note_id"])
                info = call_tool("notes_info", {"notes": [note["note_id"]]})
                assert info.get("isError") is not True, f"Setup failed (notes_info): {info}"
                cards[deck].append(info["notes"][0]["cards"][0])
    except BaseException:
        if note_ids:
            call_tool("delete_notes", {"notes": note_ids, "confirmDeletion": True})
        raise
    return layout, cards, note_ids


def _stats_by_name(listing: dict) -> dict[str, dict]:
    return {d["name"]: d["stats"] for d in listing["decks"] if "stats" in d}


class TestListDecksNestedSummary:
    def test_summary_new_cards_not_double_counted(self):
        uid = unique_id()
        parent = f"ListStatsNest{uid}"
        before = _list_decks_with_stats()["summary"]["new_cards"]
        layout, _cards, note_ids = _build_tree(uid)
        total = sum(layout.values())  # 6
        try:
            after = _list_decks_with_stats()
            by_name = _stats_by_name(after)
            # Sanity: per-deck figures include subdecks, as the summary relies on.
            assert by_name[f"{parent}::A"]["new_count"] == 2
            assert by_name[f"{parent}::B::Deep"]["new_count"] == 2
            assert by_name[f"{parent}::B"]["new_count"] == 3
            assert by_name[parent]["new_count"] == total

            grew = after["summary"]["new_cards"] - before
            assert grew == total, (
                f"summary new_cards grew by {grew} for {total} added new cards "
                f"(nested decks double-counted, or cards in non-leaf decks missed)"
            )
        finally:
            call_tool("delete_notes", {"notes": note_ids, "confirmDeletion": True})

    def test_summary_review_cards_not_double_counted(self):
        uid = unique_id()
        parent = f"ListStatsNest{uid}"
        before = _list_decks_with_stats()["summary"]
        layout, cards, note_ids = _build_tree(uid)
        try:
            # Make the cards of two different depths due today as review cards.
            due_now = cards[f"{parent}::A"] + cards[f"{parent}::B::Deep"]
            pushed = call_tool("card_set_due_date", {"card_ids": due_now, "days": "0"})
            assert pushed.get("isError") is not True, pushed

            after = _list_decks_with_stats()
            by_name = _stats_by_name(after)
            assert by_name[parent]["review_count"] == len(due_now), by_name[parent]
            assert by_name[f"{parent}::B"]["review_count"] == 2, by_name[f"{parent}::B"]

            grew = after["summary"]["review_cards"] - before["review_cards"]
            assert grew == len(due_now), (
                f"summary review_cards grew by {grew} for {len(due_now)} cards made "
                f"due today (nested decks double-counted)"
            )
            new_grew = after["summary"]["new_cards"] - before["new_cards"]
            assert new_grew == sum(layout.values()) - len(due_now), new_grew
        finally:
            call_tool("delete_notes", {"notes": note_ids, "confirmDeletion": True})
