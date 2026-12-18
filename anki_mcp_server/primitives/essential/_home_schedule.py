"""Home-deck schedule of a card that may sit in a filtered deck.

Pure ints in, ints out, no Anki imports, so it can be used from tools,
resources and unit tests alike.
"""

_CARD_TYPE_NEW = 0
_CARD_TYPE_REV = 2

_QUEUE_TYPE_NEW = 0
_QUEUE_TYPE_LRN = 1
_QUEUE_TYPE_REV = 2
_QUEUE_TYPE_DAY_LEARN_RELEARN = 3

# rslib scheduler/timing.rs is_unix_epoch_timestamp
_UNIX_TIMESTAMP_THRESHOLD = 1_000_000_000


def home_queue_and_due(ctype: int, queue: int, due: int, odid: int, odue: int) -> tuple[int, int]:
    """Return the ``(queue, due)`` a card has in its home deck.

    A card outside a filtered deck (``odid == 0``) is returned unchanged. In a
    filtered deck ``due`` is a position in that deck (starting at -100000), the
    real due is kept in ``odue``, and a deck that does not reschedule forces the
    queue to review. This mirrors rslib's ``remove_from_filtered_deck_restoring_queue``
    and ``restore_queue_from_type``: ``odue`` replaces ``due`` when set, a
    non-negative queue is rebuilt from the card type, and a suspended/buried
    queue is kept.

    >>> home_queue_and_due(2, 2, -100000, 1, 19005)
    (2, 19005)
    >>> home_queue_and_due(0, 2, -100000, 1, 41)
    (0, 41)
    """
    if odid == 0:
        return queue, due
    if odue != 0:
        due = odue
    if queue >= 0:
        if ctype == _CARD_TYPE_NEW:
            queue = _QUEUE_TYPE_NEW
        elif ctype == _CARD_TYPE_REV:
            queue = _QUEUE_TYPE_REV
        elif due > _UNIX_TIMESTAMP_THRESHOLD:
            queue = _QUEUE_TYPE_LRN
        else:
            queue = _QUEUE_TYPE_DAY_LEARN_RELEARN
    return queue, due
