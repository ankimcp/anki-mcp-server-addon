"""Unit tests for _home_schedule.home_queue_and_due.

Pure-logic: the helper has no imports. ``conftest.py`` stubs
``anki_mcp_server.primitives`` as a non-package, so the helper is loaded as a
single file, as ``test_deck_name_helpers.py`` does.

Card type: 0 new, 1 learning, 2 review, 3 relearning.
Queue: -3/-2 buried, -1 suspended, 0 new, 1 learning (timestamp), 2 review,
3 day-learning, 4 preview.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

_HELPER_PATH = (
    Path(__file__).resolve().parent.parent.parent
    / "anki_mcp_server" / "primitives" / "essential" / "_home_schedule.py"
)
_spec = importlib.util.spec_from_file_location(
    "anki_mcp_server.primitives.essential._home_schedule", _HELPER_PATH
)
_home_schedule = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_home_schedule)

home_queue_and_due = _home_schedule.home_queue_and_due

PLACEHOLDER = -99999
TIMESTAMP = 1_800_000_000
DAY = 19005


@pytest.mark.parametrize(
    "ctype, queue, due",
    [
        (0, 0, 7),
        (2, 2, DAY),
        (1, 1, TIMESTAMP),
        (3, 3, DAY),
        (2, -1, DAY),
        (2, -2, DAY),
        (0, 4, TIMESTAMP),
        (2, 2, PLACEHOLDER),
    ],
)
def test_not_filtered_is_unchanged(ctype, queue, due):
    # odue is ignored when odid == 0
    assert home_queue_and_due(ctype, queue, due, 0, 12345) == (queue, due)


@pytest.mark.parametrize(
    "case, args, expected",
    [
        ("review", (2, 2, PLACEHOLDER, 1, DAY), (2, DAY)),
        ("new, rescheduling deck", (0, 0, PLACEHOLDER, 1, 41), (0, 41)),
        ("new, non-rescheduling deck (queue forced to 2)", (0, 2, PLACEHOLDER, 1, 41), (0, 41)),
        ("learning, timestamp odue", (1, 1, PLACEHOLDER, 1, TIMESTAMP), (1, TIMESTAMP)),
        ("learning, non-rescheduling deck", (1, 2, PLACEHOLDER, 1, TIMESTAMP), (1, TIMESTAMP)),
        ("relearning, timestamp odue", (3, 1, PLACEHOLDER, 1, TIMESTAMP), (1, TIMESTAMP)),
        ("day-learning, day-number odue", (1, 3, PLACEHOLDER, 1, 120), (3, 120)),
        ("day-relearning, day-number odue", (3, 3, PLACEHOLDER, 1, 120), (3, 120)),
        ("relearning, non-rescheduling deck, timestamp odue", (3, 2, PLACEHOLDER, 1, TIMESTAMP), (1, TIMESTAMP)),
        ("relearning, non-rescheduling deck, day-number odue", (3, 2, PLACEHOLDER, 1, 120), (3, 120)),
        ("preview queue, new card", (0, 4, PLACEHOLDER, 1, 41), (0, 41)),
        ("preview queue, review card", (2, 4, PLACEHOLDER, 1, DAY), (2, DAY)),
        ("preview queue, learning card", (1, 4, PLACEHOLDER, 1, TIMESTAMP), (1, TIMESTAMP)),
        ("suspended", (2, -1, PLACEHOLDER, 1, DAY), (-1, DAY)),
        ("buried (scheduler)", (2, -2, PLACEHOLDER, 1, DAY), (-2, DAY)),
        ("buried (user)", (0, -3, PLACEHOLDER, 1, 41), (-3, 41)),
        ("odue == 0 keeps due", (2, 2, 55, 1, 0), (2, 55)),
        ("odue == 0 keeps due, suspended", (2, -1, 55, 1, 0), (-1, 55)),
    ],
)
def test_filtered_card_gets_home_queue_and_due(case, args, expected):
    assert home_queue_and_due(*args) == expected, case


def test_docstring_examples():
    assert home_queue_and_due(2, 2, -100000, 1, 19005) == (2, 19005)
    assert home_queue_and_due(0, 2, -100000, 1, 41) == (0, 41)
