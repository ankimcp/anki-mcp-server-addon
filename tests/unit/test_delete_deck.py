"""Guard delete_deck's refusals and card accounting without a running Anki.

The fake collection models the parts of Anki that delete_deck relies on:
case-insensitive name lookup, ``children()`` (every descendant, by name
prefix), and ``remove()``, which follows rslib ``remove_decks_and_child_decks``:
it removes the deck and every descendant (never a parent), deletes cards whose
deck or home deck is a removed normal deck, and returns a filtered deck's other
cards to their home decks. Real-Anki behaviour is covered by
tests/e2e/test_delete_deck.py.
"""
from __future__ import annotations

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

    def scalar(self, sql: str, *args: int) -> int:
        assert sql.startswith("select count() from cards where did in (")
        ids = set(args[: len(args) // 2])
        return sum(1 for c in self._decks.cards if c.did in ids or c.odid in ids)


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
        assert result["cards_deleted"] == 0
        assert col.decks.removed == [[12]]

    def test_by_id_deletes_subdecks_and_never_parents(self, delete_deck, make_col):
        col = make_col(TREE)
        result = delete_deck(deck_id=11)

        assert result["deleted_decks"] == ["Prep::SD", "Prep::SD::Caching"]
        assert "1 subdeck" in result["message"]
        assert col.decks.removed == [[11]]
        assert {"Prep", "Prep::Behavioral"} <= {d["name"] for d in col.decks.decks.values()}


class TestCards:
    def test_refuses_deck_whose_subdeck_holds_cards(self, delete_deck, make_col, handler_error):
        col = make_col(TREE, [Card(12), Card(12)])
        with pytest.raises(handler_error) as exc:
            delete_deck(deck_name="Prep")

        assert exc.value.code == "validation_error"
        assert "2 cards" in exc.value.message
        assert "delete_cards" in exc.value.hint
        assert col.decks.removed == []

    def test_counts_cards_whose_home_deck_is_in_the_tree(self, delete_deck, make_col, handler_error):
        # A card from Prep::SD sitting in a filtered deck elsewhere is deleted with Prep::SD.
        decks = TREE + [_deck(30, "Cram", dyn=1)]
        col = make_col(decks, [Card(30, odid=11)])
        with pytest.raises(handler_error):
            delete_deck(deck_name="Prep::SD")
        assert col.decks.removed == []

    def test_delete_cards_reports_anki_count(self, delete_deck, make_col):
        col = make_col(TREE, [Card(10), Card(12), Card(13), Card(20)])
        result = delete_deck(deck_name="Prep", delete_cards=True)

        assert result["cards_deleted"] == 3
        assert result["deleted_decks"] == [
            "Prep", "Prep::Behavioral", "Prep::SD", "Prep::SD::Caching",
        ]
        assert col.decks.cards == [Card(20)]

    def test_filtered_subdeck_holding_outside_cards_is_not_a_card_loss(self, delete_deck, make_col):
        # Cards in a filtered subdeck whose home is outside the tree go home.
        decks = TREE + [_deck(14, "Prep::Cram", dyn=1)]
        col = make_col(decks, [Card(14, odid=20)])
        result = delete_deck(deck_name="Prep")

        assert result["cards_deleted"] == 0
        assert "Prep::Cram" in result["deleted_decks"]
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
            delete_deck(deck_name="Cram", delete_cards=True)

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
