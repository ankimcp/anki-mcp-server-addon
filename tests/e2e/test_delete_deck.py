"""E2E tests for delete_deck.

delete_deck only deletes decks that hold no cards: a tree with any card is
refused and nothing is deleted. Tests that create decks remove them in
``finally`` blocks (notes first, then the deck), also when an assertion fails.
"""
from __future__ import annotations

import re

from ._filtered_deck_support import pull_into_filtered_deck
from .conftest import unique_id
from .helpers import (
    call_tool,
    card_deck_name,
    create_basic_card,
    deck_names,
    delete_filtered_deck,
    delete_notes_of_cards,
    list_tools,
)


def _create(name: str) -> int:
    created = call_tool("create_deck", {"deck_name": name})
    assert created.get("isError") is not True, created
    return created["deckId"]


def _cleanup(card_ids: list[int], *deck_roots: str) -> None:
    """Best-effort teardown: delete the cards' notes, then each deck tree."""
    if card_ids:
        delete_notes_of_cards(card_ids)
    for root in deck_roots:
        try:
            result = call_tool("delete_deck", {"deck_name": root})
        except Exception as e:
            print(f"cleanup failed: could not delete deck {root!r}, left behind: {e}")
            continue
        # A deck the test already deleted is not a cleanup failure.
        if result.get("isError") is True and "not_found" not in str(result):
            print(f"cleanup failed: delete_deck refused deck {root!r}, left behind: {result}")


def _card_decks(card_id: int) -> tuple[str, str | None]:
    """Return (home deck name, filtered deck name or None) of a card."""
    result = call_tool("present_card", {"card_id": card_id})
    assert result.get("isError") is not True, result
    return result["card"]["deck_name"], result["card"]["filtered_deck_name"]


def _note_exists(uid: str) -> bool:
    found = call_tool("find_notes", {"query": f'"Front:Q {uid}"'})
    return bool(found["noteIds"])


class TestDeleteDeckSchema:
    def test_delete_cards_is_not_a_parameter(self):
        tool = next(t for t in list_tools() if t["name"] == "delete_deck")
        assert set(tool["inputSchema"]["properties"]) == {"deck_name", "deck_id"}
        assert "delete_cards" not in tool["description"]
        assert "cards_deleted" not in tool["description"]


class TestDeleteEmptyDecks:
    def test_by_name_deletes_subdecks_and_keeps_parent(self):
        root = f"E2E::DelDeck_{unique_id()}"
        try:
            _create(f"{root}::SD::Caching")
            _create(f"{root}::Behavioral")

            result = call_tool("delete_deck", {"deck_name": f"{root}::SD"})

            assert result.get("isError") is not True, result
            assert result["deleted_decks"] == [f"{root}::SD", f"{root}::SD::Caching"]
            assert set(result) == {"deleted_decks", "message"}
            assert result["message"] == f'Deleted deck "{root}::SD" and 1 subdeck'
            names = deck_names()
            assert f"{root}::SD" not in names
            assert f"{root}::SD::Caching" not in names
            assert {root, f"{root}::Behavioral"} <= names
        finally:
            _cleanup([], root)

    def test_leaf_deck_message(self):
        root = f"E2E::DelDeckLeaf_{unique_id()}"
        try:
            _create(root)

            result = call_tool("delete_deck", {"deck_name": root})

            assert result.get("isError") is not True, result
            assert set(result) == {"deleted_decks", "message"}
            assert result["message"] == f'Deleted deck "{root}"'
            assert "card" not in result["message"]
        finally:
            _cleanup([], root)

    def test_by_id(self):
        name = f"E2E::DelDeckById_{unique_id()}"
        try:
            deck_id = _create(name)

            result = call_tool("delete_deck", {"deck_id": deck_id})

            assert result.get("isError") is not True, result
            assert result["deleted_decks"] == [name]
            assert name not in deck_names()
        finally:
            _cleanup([], name)

    def test_name_lookup_is_case_insensitive(self):
        name = f"E2E::DelDeckCase_{unique_id()}"
        try:
            _create(name)

            result = call_tool("delete_deck", {"deck_name": name.upper()})

            assert result.get("isError") is not True, result
            assert result["deleted_decks"] == [name]
        finally:
            _cleanup([], name)


class TestDeleteDeckWithCards:
    def test_refuses_card_in_subdeck_and_changes_nothing(self):
        uid = unique_id()
        root = f"E2E::DelDeckCards_{uid}"
        card_id = None
        try:
            card_id = create_basic_card(uid, f"{root}::Child")

            refused = call_tool("delete_deck", {"deck_name": root})

            assert refused.get("isError") is True, refused
            text = str(refused)
            assert re.search(
                rf'Deck "{re.escape(root)}" and its subdecks hold 1 card, so it was not deleted',
                text,
            ), text
            assert "card_change_deck" in text
            assert "delete_notes" in text
            assert "delete_cards" not in text
            assert {root, f"{root}::Child"} <= deck_names()
            assert card_deck_name(card_id) == f"{root}::Child"
            assert _note_exists(uid)
        finally:
            _cleanup([card_id] if card_id else [], root)

    def test_refusal_counts_cards_in_the_tree(self):
        uid = unique_id()
        root = f"E2E::DelDeckCount_{uid}"
        card_ids: list[int] = []
        try:
            card_ids.append(create_basic_card(f"{uid}a", f"{root}::A"))
            card_ids.append(create_basic_card(f"{uid}b", f"{root}::B"))

            refused = call_tool("delete_deck", {"deck_name": root})

            assert refused.get("isError") is True, refused
            assert re.search(r"hold 2 cards, so it was not deleted", str(refused)), refused
            assert {f"{root}::A", f"{root}::B"} <= deck_names()
            assert _note_exists(f"{uid}a") and _note_exists(f"{uid}b")
        finally:
            _cleanup(card_ids, root)

    def test_cards_moved_out_with_card_change_deck_then_deck_deletes(self):
        uid = unique_id()
        root = f"E2E::DelDeckMove_{uid}"
        target = f"E2E::DelDeckMoveTarget_{uid}"
        card_id = None
        try:
            card_id = create_basic_card(uid, f"{root}::Child")
            _create(target)

            moved = call_tool("card_change_deck", {"card_ids": [card_id], "deck": target})
            assert moved.get("isError") is not True, moved

            result = call_tool("delete_deck", {"deck_name": root})

            assert result.get("isError") is not True, result
            assert result["deleted_decks"] == [root, f"{root}::Child"]
            assert card_deck_name(card_id) == target
            assert _note_exists(uid)
        finally:
            _cleanup([card_id] if card_id else [], root, target)

    def test_deck_deletes_after_its_notes_are_deleted(self):
        uid = unique_id()
        root = f"E2E::DelDeckNotes_{uid}"
        card_id = None
        try:
            card_id = create_basic_card(uid, root)
            assert call_tool("delete_deck", {"deck_name": root}).get("isError") is True

            delete_notes_of_cards([card_id])
            result = call_tool("delete_deck", {"deck_name": root})

            assert result.get("isError") is not True, result
            assert result["deleted_decks"] == [root]
            assert root not in deck_names()
        finally:
            _cleanup([card_id] if card_id else [], root)

    def test_filtered_subdeck_returns_outside_cards_home(self):
        uid = unique_id()
        home = f"E2E::DelDeckHome_{uid}"
        root = f"E2E::DelDeckFiltered_{uid}"
        card_id = None
        try:
            card_id = create_basic_card(uid, home)
            _create(root)
            filtered = call_tool("filtered_deck_upsert", {
                "name": f"{root}::Cram",
                "search_terms": [{"search": f'deck:"{home}"', "limit": 10}],
            })
            assert filtered.get("isError") is not True, filtered
            # present_card: deck_name is the home deck, filtered_deck_name the one it is studied from
            assert _card_decks(card_id) == (home, f"{root}::Cram")

            result = call_tool("delete_deck", {"deck_name": root})

            assert result.get("isError") is not True, result
            assert result["deleted_decks"] == [root, f"{root}::Cram"]
            assert set(result) == {"deleted_decks", "message"}
            assert _card_decks(card_id) == (home, None)
            assert home in deck_names()
            assert _note_exists(uid)
        finally:
            _cleanup([card_id] if card_id else [], root, home)

    def test_refuses_card_whose_home_is_in_tree_but_sits_in_outside_filtered_deck(self):
        uid = unique_id()
        root = f"E2E::DelDeckAway_{uid}"
        outside = f"E2E::DelDeckAwayCram_{uid}"
        target = f"E2E::DelDeckAwayTarget_{uid}"
        card_id = None
        fd_id = None
        try:
            card_id = create_basic_card(uid, f"{root}::Child")
            fd_id = pull_into_filtered_deck(card_id, outside)
            assert _card_decks(card_id) == (f"{root}::Child", outside)

            refused = call_tool("delete_deck", {"deck_name": root})

            assert refused.get("isError") is True, refused
            text = str(refused)
            assert "hold 1 card, so it was not deleted" in text, text
            assert "filtered deck" in text
            assert "card_change_deck" in text
            assert "filtered_deck_empty" not in text
            assert "filtered_deck_delete" not in text
            assert {root, f"{root}::Child", outside} <= deck_names()
            assert _card_decks(card_id) == (f"{root}::Child", outside)
            assert _note_exists(uid)

            _create(target)
            moved = call_tool("card_change_deck", {"card_ids": [card_id], "deck": target})
            assert moved.get("isError") is not True, moved
            assert _card_decks(card_id) == (target, None)
            assert outside in deck_names()

            result = call_tool("delete_deck", {"deck_name": root})

            assert result.get("isError") is not True, result
            assert result["deleted_decks"] == [root, f"{root}::Child"]
            assert card_deck_name(card_id) == target
            assert _note_exists(uid)
        finally:
            if fd_id is not None:
                delete_filtered_deck(fd_id)
            _cleanup([card_id] if card_id else [], root, target)

    def test_refuses_filtered_subdeck_holding_card_whose_home_is_in_tree(self):
        uid = unique_id()
        root = f"E2E::DelDeckInside_{uid}"
        home = f"{root}::Home"
        cram = f"{root}::Cram"
        card_id = None
        fd_id = None
        try:
            card_id = create_basic_card(uid, home)
            fd_id = pull_into_filtered_deck(card_id, cram)
            assert _card_decks(card_id) == (home, cram)

            refused = call_tool("delete_deck", {"deck_name": root})

            assert refused.get("isError") is True, refused
            assert "hold 1 card, so it was not deleted" in str(refused), refused
            assert {root, home, cram} <= deck_names()
            assert _card_decks(card_id) == (home, cram)
            assert _note_exists(uid)
        finally:
            if fd_id is not None:
                delete_filtered_deck(fd_id)
            _cleanup([card_id] if card_id else [], root)


class TestDeleteDeckRefusals:
    def test_default_deck(self):
        result = call_tool("delete_deck", {"deck_id": 1})
        assert result.get("isError") is True, result
        assert "default deck" in str(result)
        assert 1 in {d["deck_id"] for d in call_tool("list_decks")["decks"]}

    def test_filtered_deck(self):
        created = call_tool("filtered_deck_upsert", {
            "name": f"E2E::DelDeckCram_{unique_id()}",
            "search_terms": [{"search": f"tag:missing-{unique_id()}", "limit": 1}],
            "allow_empty": True,
        })
        assert created.get("isError") is not True, created
        try:
            result = call_tool("delete_deck", {"deck_id": created["deck_id"]})
            assert result.get("isError") is True, result
            assert "filtered_deck_delete" in str(result)
            assert created["name"] in deck_names()
        finally:
            delete_filtered_deck(created["deck_id"])

    def test_unknown_deck_is_not_created(self):
        name = f"E2E::DelDeckMissing_{unique_id()}"
        result = call_tool("delete_deck", {"deck_name": name})
        assert result.get("isError") is True, result
        assert "not_found" in str(result)
        assert name not in deck_names()

    def test_name_and_id_together(self):
        name = f"E2E::DelDeckBoth_{unique_id()}"
        try:
            deck_id = _create(name)
            result = call_tool("delete_deck", {"deck_name": name, "deck_id": deck_id})
            assert result.get("isError") is True, result
            assert "exactly one" in str(result)
            assert name in deck_names()
        finally:
            _cleanup([], name)
