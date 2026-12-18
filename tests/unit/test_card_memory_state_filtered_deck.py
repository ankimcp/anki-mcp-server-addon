"""``get_card_memory_state`` must report a card's HOME schedule while it sits in
a filtered deck.

In a filtered deck Anki keeps the real due in ``odue`` (home deck in ``odid``)
and overwrites ``due`` with a placeholder position starting at -100000; a
deck that does not reschedule also forces ``queue`` to 2. The tool's
``_extract_card_state`` must not report that placeholder as ``due``, name the
forced queue, or compute ``elapsed_days`` / ``retrievability`` from it.

The real ``_extract_card_state`` is exercised with a fake card (plain
attributes) and a fake collection that only provides ``sched.today``.
``conftest.py`` stubs ``anki_mcp_server.primitives`` as a non-package, so the
tool module is loaded by file under its real dotted name, lazily in a fixture
(like ``sync_tool``): loading it at import time would register the ``@Tool``
before conftest's real-primitives discovery runs and trip the duplicate-tool
check. ``_home_schedule`` is registered under its dotted name first so the tool
can import it (relative ``.._home_schedule``) once it does.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_ESSENTIAL = (
    Path(__file__).resolve().parent.parent.parent
    / "anki_mcp_server" / "primitives" / "essential"
)
_PKG = "anki_mcp_server.primitives.essential"
_TOOL_NAME = f"{_PKG}.tools.get_card_memory_state_tool"
_HELPER_NAME = f"{_PKG}._home_schedule"

TODAY = 19010
PLACEHOLDER = -100000
HOME_DECK = 7
FILTERED_DECK_ODID = HOME_DECK
IVL = 40
DUE = 19040  # elapsed = TODAY - (DUE - IVL) = 10
STABILITY = 20.0
TIMESTAMP = 1_800_000_000


def _load_by_file(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def extract_card_state():
    import anki_mcp_server  # real top-level package (idempotent import)

    _load_by_file(_HELPER_NAME, _ESSENTIAL / "_home_schedule.py")
    tool = _load_by_file(_TOOL_NAME, _ESSENTIAL / "tools" / "get_card_memory_state_tool.py")
    return tool._extract_card_state


class _FakeCol:
    def __init__(self, today: int = TODAY):
        self.sched = SimpleNamespace(today=today)


def _card(*, type, queue, due, ivl=IVL, odid=0, odue=0, memory_state="default", cid=111):
    if memory_state == "default":
        memory_state = SimpleNamespace(stability=STABILITY, difficulty=5.5)
    return SimpleNamespace(
        id=cid, type=type, queue=queue, due=due, ivl=ivl, odid=odid, odue=odue,
        reps=4, lapses=1, memory_state=memory_state,
    )


def _extract(fn, card):
    return fn(_FakeCol(), card, False)


def test_review_card_at_home(extract_card_state):
    info = _extract(extract_card_state, _card(type=2, queue=2, due=DUE))
    assert info["due"] == DUE
    assert info["queue"] == "review"
    assert info["type"] == "review"
    assert info["elapsed_days"] == 10
    assert info["retrievability"] == 0.9474  # 180 / 190
    assert info["stability"] == STABILITY


def test_review_card_in_rescheduling_filtered_deck_matches_home(extract_card_state):
    home = _extract(extract_card_state, _card(type=2, queue=2, due=DUE))
    filtered = _extract(
        extract_card_state,
        _card(type=2, queue=2, due=PLACEHOLDER, odid=FILTERED_DECK_ODID, odue=DUE),
    )
    assert filtered["due"] == DUE, "placeholder position reported as due"
    assert filtered["queue"] == "review"
    assert filtered["elapsed_days"] == 10, "elapsed_days computed from placeholder due"
    assert filtered["retrievability"] == 0.9474
    assert filtered == home


@pytest.mark.parametrize(
    "label, type_, home_queue, home_due, expected_queue, ivl",
    [
        ("new", 0, 0, 41, "new", 0),
        ("learning", 1, 1, TIMESTAMP, "learning", 0),
        ("relearning", 3, 3, DUE, "day_learning", 5),
    ],
)
def test_non_rescheduling_filtered_deck_forces_queue_2_but_reports_home_queue(
    extract_card_state, label, type_, home_queue, home_due, expected_queue, ivl
):
    home = _extract(
        extract_card_state, _card(type=type_, queue=home_queue, due=home_due, ivl=ivl)
    )
    filtered = _extract(
        extract_card_state,
        _card(type=type_, queue=2, due=PLACEHOLDER, ivl=ivl,
              odid=FILTERED_DECK_ODID, odue=home_due),
    )
    assert home["queue"] == expected_queue
    assert filtered["queue"] == expected_queue, f"{label}: forced queue 2 reported as 'review'"
    assert filtered["due"] == home_due
    assert filtered == home


@pytest.mark.parametrize("odue", [0, 12345])
def test_card_not_in_filtered_deck_is_unaffected(extract_card_state, odue):
    # odid == 0: odue is meaningless and must be ignored
    card = _card(type=2, queue=2, due=DUE, odid=0, odue=odue)
    info = _extract(extract_card_state, card)
    assert info["due"] == DUE
    assert info["queue"] == "review"
    assert info["elapsed_days"] == 10
    assert info["retrievability"] == 0.9474


def test_suspended_card_in_filtered_deck_keeps_suspended_queue(extract_card_state):
    info = _extract(
        extract_card_state,
        _card(type=2, queue=-1, due=PLACEHOLDER, odid=FILTERED_DECK_ODID, odue=DUE),
    )
    assert info["queue"] == "suspended"
    assert info["due"] == DUE
    assert info["elapsed_days"] == 10
