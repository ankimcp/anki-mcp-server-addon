"""E2E tests for delete_deck."""
from __future__ import annotations

from .conftest import unique_id
from .helpers import (
    call_tool,
    card_deck_name,
    create_basic_card,
    deck_names,
    delete_filtered_deck,
)


def _create(name: str) -> int:
    created = call_tool("create_deck", {"deck_name": name})
    assert created.get("isError") is not True, created
    return created["deckId"]


class TestDeleteEmptyDecks:
    def test_by_name_deletes_subdecks_and_keeps_parent(self):
        root = f"E2E::DelDeck_{unique_id()}"
        _create(f"{root}::SD::Caching")
        _create(f"{root}::Behavioral")

        result = call_tool("delete_deck", {"deck_name": f"{root}::SD"})

        assert result.get("isError") is not True, result
        assert result["deleted_decks"] == [f"{root}::SD", f"{root}::SD::Caching"]
        assert result["cards_deleted"] == 0
        names = deck_names()
        assert f"{root}::SD" not in names
        assert f"{root}::SD::Caching" not in names
        assert {root, f"{root}::Behavioral"} <= names

    def test_by_id(self):
        name = f"E2E::DelDeckById_{unique_id()}"
        deck_id = _create(name)

        result = call_tool("delete_deck", {"deck_id": deck_id})

        assert result.get("isError") is not True, result
        assert result["deleted_decks"] == [name]
        assert name not in deck_names()

    def test_name_lookup_is_case_insensitive(self):
        name = f"E2E::DelDeckCase_{unique_id()}"
        _create(name)

        result = call_tool("delete_deck", {"deck_name": name.upper()})

        assert result.get("isError") is not True, result
        assert result["deleted_decks"] == [name]


class TestDeleteDeckWithCards:
    def test_refuses_card_in_subdeck_then_deletes_with_flag(self):
        uid = unique_id()
        root = f"E2E::DelDeckCards_{uid}"
        card_id = create_basic_card(uid, f"{root}::Child")

        refused = call_tool("delete_deck", {"deck_name": root})
        assert refused.get("isError") is True, refused
        assert "1 card" in str(refused)
        assert "delete_cards" in str(refused)
        assert {root, f"{root}::Child"} <= deck_names()
        assert card_deck_name(card_id) == f"{root}::Child"

        deleted = call_tool("delete_deck", {"deck_name": root, "delete_cards": True})
        assert deleted.get("isError") is not True, deleted
        assert deleted["deleted_decks"] == [root, f"{root}::Child"]
        assert deleted["cards_deleted"] == 1
        found = call_tool("find_notes", {"query": f'"Front:Q {uid}"'})
        assert found["noteIds"] == [], found

    def test_filtered_subdeck_returns_outside_cards_home(self):
        uid = unique_id()
        home = f"E2E::DelDeckHome_{uid}"
        root = f"E2E::DelDeckFiltered_{uid}"
        card_id = create_basic_card(uid, home)
        _create(root)
        filtered = call_tool("filtered_deck_upsert", {
            "name": f"{root}::Cram",
            "search_terms": [{"search": f'deck:"{home}"', "limit": 10}],
        })
        assert filtered.get("isError") is not True, filtered
        assert card_deck_name(card_id) == f"{root}::Cram"

        result = call_tool("delete_deck", {"deck_name": root})

        assert result.get("isError") is not True, result
        assert result["deleted_decks"] == [root, f"{root}::Cram"]
        assert result["cards_deleted"] == 0
        assert card_deck_name(card_id) == home


class TestDeleteDeckRefusals:
    def test_default_deck(self):
        result = call_tool("delete_deck", {"deck_id": 1})
        assert result.get("isError") is True, result
        assert "default deck" in str(result)
        assert 1 in {d["id"] for d in call_tool("list_decks")["decks"]}

    def test_filtered_deck(self):
        created = call_tool("filtered_deck_upsert", {
            "name": f"E2E::DelDeckCram_{unique_id()}",
            "search_terms": [{"search": f"tag:missing-{unique_id()}", "limit": 1}],
            "allow_empty": True,
        })
        assert created.get("isError") is not True, created
        try:
            result = call_tool(
                "delete_deck", {"deck_id": created["deck_id"], "delete_cards": True}
            )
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
        deck_id = _create(name)
        result = call_tool("delete_deck", {"deck_name": name, "deck_id": deck_id})
        assert result.get("isError") is True, result
        assert "exactly one" in str(result)
        assert name in deck_names()
