"""Guard delete_deck's refusals and card accounting without a running Anki.

The fake database runs the tool's real SQL (with its real positional arguments)
against an in-memory sqlite ``cards`` table built from the fake cards, so a
change to the emptiness query is caught here.

The fake collection models the parts of Anki that delete_deck relies on:
case-insensitive name lookup, ``children()`` (every descendant, by name
prefix), and ``remove()``, which follows rslib ``remove_decks_and_child_decks``:
it removes the deck and every descendant (never a parent), deletes cards whose
deck or home deck is a removed normal deck, and returns a filtered deck's other
cards to their home decks. delete_deck must never reach that card deletion: it
only removes decks that hold no cards. Real-Anki behaviour is covered by
tests/e2e/test_delete_deck.py.
"""
from __future__ import annotations

import sqlite3
import sys
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest


@dataclass(frozen=True)
class Card:
    did: int
    odid: int = 0


class FakeDecks:
    def __init__(self, decks: dict[int, dict[str, Any]], cards: list[Card]) -> None:
        self.decks = decks
        self.cards = cards
        self.removed: list[list[int]] = []

    def id_for_name(self, name: str) -> int | None:
        return next(
            (d["id"] for d in self.decks.values() if d["name"].casefold() == name.casefold()),
            None,
        )

    def get_legacy(self, did: int) -> dict[str, Any] | None:
        deck = self.decks.get(did)
        return dict(deck) if deck else None

    def children(self, did: int) -> list[tuple[str, int]]:
        prefix = self.decks[did]["name"] + "::"
        return sorted(
            (d["name"], d["id"]) for d in self.decks.values() if d["name"].startswith(prefix)
        )

    def remove(self, dids: list[int]) -> SimpleNamespace:
        self.removed.append(list(dids))
        tree = [dids[0]] + [child_id for _, child_id in self.children(dids[0])]
        normal = {did for did in tree if not self.decks[did]["dyn"]}
        deleted = [c for c in self.cards if c.did in normal or c.odid in normal]
        kept = [c for c in self.cards if c not in deleted]
        self.cards = [Card(c.odid) if c.did in tree and c.odid else c for c in kept]
        for did in tree:
            del self.decks[did]
        return SimpleNamespace(count=len(deleted))


class FakeDb:
    def __init__(self, decks: FakeDecks) -> None:
        self._decks = decks

    def scalar(self, sql: str, *args: Any) -> Any:
        """Run the tool's real SQL on a sqlite copy of the cards (positional args, like Anki's)."""
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("create table cards (id integer primary key, did integer, odid integer)")
            conn.executemany(
                "insert into cards (id, did, odid) values (?, ?, ?)",
                [(i, c.did, c.odid) for i, c in enumerate(self._decks.cards, start=1)],
            )
            row = conn.execute(sql, args).fetchone()
        finally:
            conn.close()
        return row[0] if row else None


def _deck(did: int, name: str, dyn: int = 0) -> dict[str, Any]:
    return {"id": did, "name": name, "dyn": dyn}


@pytest.fixture
def delete_deck(real_mcp):
    from anki_mcp_server.tool_decorator import _registry

    return _registry["delete_deck"]["original"]


@pytest.fixture
def handler_error(delete_deck):
    return sys.modules[delete_deck.__module__].HandlerError


@pytest.fixture
def make_col(install_mw):
    def _make(decks: list[dict[str, Any]], cards: list[Card] = ()) -> SimpleNamespace:
        fake = FakeDecks({d["id"]: d for d in decks}, list(cards))
        col = SimpleNamespace(decks=fake, db=FakeDb(fake))
        install_mw(SimpleNamespace(col=col))
        return col

    return _make


TREE = [
    _deck(1, "Default"),
    _deck(10, "Prep"),
    _deck(11, "Prep::SD"),
    _deck(12, "Prep::SD::Caching"),
    _deck(13, "Prep::Behavioral"),
    _deck(20, "Other"),
]


class TestDeletesEmptyDecks:
    def test_by_name_case_insensitive(self, delete_deck, make_col):
        col = make_col(TREE)
        result = delete_deck(deck_name="prep::sd::caching")

        assert result["deleted_decks"] == ["Prep::SD::Caching"]
        assert result["message"] == 'Deleted deck "Prep::SD::Caching"'
        assert col.decks.removed == [[12]]

    def test_by_id_deletes_subdecks_and_never_parents(self, delete_deck, make_col):
        col = make_col(TREE)
        result = delete_deck(deck_id=11)

        assert result["deleted_decks"] == ["Prep::SD", "Prep::SD::Caching"]
        assert result["message"] == 'Deleted deck "Prep::SD" and 1 subdeck'
        assert col.decks.removed == [[11]]
        assert {"Prep", "Prep::Behavioral"} <= {d["name"] for d in col.decks.decks.values()}

    def test_empty_tree_with_empty_subdecks_pluralizes_message(self, delete_deck, make_col):
        col = make_col(TREE)
        result = delete_deck(deck_name="Prep")

        assert result["deleted_decks"] == [
            "Prep", "Prep::Behavioral", "Prep::SD", "Prep::SD::Caching",
        ]
        assert result["message"] == 'Deleted deck "Prep" and 3 subdecks'
        assert col.decks.removed == [[10]]

    def test_response_has_exactly_deleted_decks_and_message(self, delete_deck, make_col):
        make_col(TREE)
        result = delete_deck(deck_name="Prep::SD::Caching")

        assert set(result) == {"deleted_decks", "message"}
        assert "card" not in result["message"]


class TestSchema:
    def test_delete_cards_is_not_a_parameter(self, tools_list):
        tool = next(t for t in tools_list if t.name == "delete_deck")
        assert set(tool.inputSchema["properties"]) == {"deck_name", "deck_id"}

    def test_delete_cards_is_not_accepted_by_the_handler(self, delete_deck, make_col):
        make_col(TREE)
        with pytest.raises(TypeError):
            delete_deck(deck_name="Prep::SD::Caching", delete_cards=True)

    def test_description_mentions_neither_delete_cards_nor_cards_deleted(self, tools_list):
        tool = next(t for t in tools_list if t.name == "delete_deck")
        assert "delete_cards" not in tool.description
        assert "cards_deleted" not in tool.description


class TestCardsAreNeverDeleted:
    @staticmethod
    def _snapshot(col):
        return (
            {did: dict(d) for did, d in col.decks.decks.items()},
            list(col.decks.cards),
            list(col.decks.removed),
        )

    def test_refuses_deck_whose_subdeck_holds_cards(self, delete_deck, make_col, handler_error):
        col = make_col(TREE, [Card(12), Card(12)])
        before = self._snapshot(col)
        with pytest.raises(handler_error) as exc:
            delete_deck(deck_name="Prep")

        assert exc.value.code == "validation_error"
        assert exc.value.message == (
            'Deck "Prep" and its subdecks hold 2 cards, so it was not deleted'
        )
        assert self._snapshot(col) == before
        assert exc.value.data == {"deck_id": 10, "deck_name": "Prep", "card_count": 2}

    def test_refusal_hint_points_to_alternatives_not_delete_cards(
        self, delete_deck, make_col, handler_error
    ):
        make_col(TREE, [Card(12)])
        with pytest.raises(handler_error) as exc:
            delete_deck(deck_name="Prep")

        assert "card_change_deck" in exc.value.hint
        assert "delete_notes" in exc.value.hint
        assert "delete_cards" not in exc.value.hint
        assert "filtered_deck_empty" not in exc.value.hint
        assert "filtered_deck_delete" not in exc.value.hint

    def test_refuses_filtered_subdeck_holding_card_whose_home_is_in_the_tree(
        self, delete_deck, make_col, handler_error
    ):
        decks = TREE + [_deck(14, "Prep::Cram", dyn=1)]
        col = make_col(decks, [Card(14, odid=12)])
        before = self._snapshot(col)
        with pytest.raises(handler_error) as exc:
            delete_deck(deck_name="Prep")

        assert exc.value.data["card_count"] == 1
        assert self._snapshot(col) == before

    def test_refusal_message_singular_for_one_card(self, delete_deck, make_col, handler_error):
        make_col(TREE, [Card(10)])
        with pytest.raises(handler_error) as exc:
            delete_deck(deck_name="Prep")

        assert exc.value.message == (
            'Deck "Prep" and its subdecks hold 1 card, so it was not deleted'
        )

    def test_refuses_card_in_the_deck_itself(self, delete_deck, make_col, handler_error):
        col = make_col(TREE, [Card(12)])
        before = self._snapshot(col)
        with pytest.raises(handler_error) as exc:
            delete_deck(deck_id=12)

        assert exc.value.data["card_count"] == 1
        assert self._snapshot(col) == before

    def test_counts_cards_whose_home_deck_is_in_the_tree(self, delete_deck, make_col, handler_error):
        # A card from Prep::SD sitting in a filtered deck elsewhere is still Prep::SD's.
        decks = TREE + [_deck(30, "Cram", dyn=1)]
        col = make_col(decks, [Card(30, odid=11)])
        before = self._snapshot(col)
        with pytest.raises(handler_error) as exc:
            delete_deck(deck_name="Prep::SD")

        assert exc.value.data["card_count"] == 1
        assert self._snapshot(col) == before

    def test_filtered_subdeck_holding_outside_cards_is_not_a_card_loss(self, delete_deck, make_col):
        # Cards in a filtered subdeck whose home is outside the tree go home.
        decks = TREE + [_deck(14, "Prep::Cram", dyn=1)]
        col = make_col(decks, [Card(14, odid=20)])
        result = delete_deck(deck_name="Prep")

        assert "Prep::Cram" in result["deleted_decks"]
        assert set(result) == {"deleted_decks", "message"}
        assert col.decks.cards == [Card(20)]


class TestRefusals:
    def test_default_deck(self, delete_deck, make_col, handler_error):
        col = make_col(TREE)
        with pytest.raises(handler_error, match="default deck"):
            delete_deck(deck_id=1)
        assert col.decks.removed == []

    def test_tree_containing_renamed_default_deck(self, delete_deck, make_col, handler_error):
        col = make_col([_deck(10, "Prep"), _deck(1, "Prep::Default")])
        with pytest.raises(handler_error, match="default deck"):
            delete_deck(deck_name="Prep")
        assert col.decks.removed == []

    def test_filtered_deck_points_to_filtered_deck_delete(self, delete_deck, make_col, handler_error):
        col = make_col(TREE + [_deck(30, "Cram", dyn=1)])
        with pytest.raises(handler_error) as exc:
            delete_deck(deck_name="Cram")

        assert "filtered_deck_delete" in exc.value.hint
        assert col.decks.removed == []

    @pytest.mark.parametrize(
        "kwargs, code",
        [
            ({"deck_name": "Missing"}, "not_found"),
            ({"deck_id": 999}, "not_found"),
            ({}, "validation_error"),
            ({"deck_name": "   "}, "validation_error"),
            ({"deck_name": "Prep", "deck_id": 10}, "validation_error"),
        ],
    )
    def test_lookup_errors(self, delete_deck, make_col, handler_error, kwargs, code):
        col = make_col(TREE)
        with pytest.raises(handler_error) as exc:
            delete_deck(**kwargs)

        assert exc.value.code == code
        assert col.decks.removed == []
