from typing import Annotated, Any

from pydantic import Field

from ....tool_decorator import Tool
from ....handler_wrappers import HandlerError


def _find_open_browser() -> Any:
    """Return the open Card Browser window, or None.

    A closed Browser is hidden and only deferred-deleted, so it can linger as a
    top-level widget for a while; visibility is what tells an open one apart.
    """
    from aqt.browser import Browser
    from aqt.qt import QApplication

    for widget in QApplication.topLevelWidgets():
        if isinstance(widget, Browser) and widget.isVisible():
            return widget
    return None


@Tool(
    "gui_select_card",
    "Select a specific card in an open Card Browser window. "
    "Returns true if browser is open and card was selected, false if browser is not open, "
    "and an error if the card is not in the browser's current results (run gui_browse with a query that includes it). "
    "For when the user asks to select a card in the browser, in note editing/creation "
    "workflows; not part of a review session. "
    "The Card Browser must already be open (gui_browse opens it).",
    title="Select Card in Browser",
    write=False,
)
def gui_select_card(
    card_id: Annotated[int, Field(description="Card to select in the open browser")],
) -> dict[str, Any]:
    from aqt import mw

    if mw is None or mw.col is None:
        raise HandlerError("Anki not ready", hint="Open a profile in Anki first")

    browser = _find_open_browser()

    if browser is None:
        return {
            "success": True,
            "selected": False,
            "cardId": card_id,
            "browserOpen": False,
            "message": "Card Browser is not open",
            "hint": "Use gui_browse to open the Card Browser first, then try selecting the card again.",
        }

    try:
        card = mw.col.get_card(card_id)
        if not card:
            raise HandlerError(
                f"Card {card_id} not found",
                hint="Card ID not found. Make sure the card exists and is visible in the current browser search.",
                cardId=card_id,
                browserOpen=True,
            )
    except HandlerError:
        raise
    except Exception:
        raise HandlerError(
            f"Card {card_id} not found",
            hint="Card ID not found. Make sure the card exists and is visible in the current browser search.",
            cardId=card_id,
            browserOpen=True,
        )

    browser.table.select_single_card(card_id)
    # In notes mode the note's row is selected and every card of it is returned.
    if card_id not in browser.table.get_selected_card_ids():
        raise HandlerError(
            f"Card {card_id} is not in the current browser results",
            hint="Run gui_browse with a query that includes the card (e.g. "
            f'"cid:{card_id}"), then try selecting it again.',
            cardId=card_id,
            browserOpen=True,
        )

    browser.activateWindow()

    return {
        "success": True,
        "selected": True,
        "cardId": card_id,
        "browserOpen": True,
        "message": f"Successfully selected card {card_id} in Card Browser",
        "hint": f'The card is now selected. To edit the note behind it, get its note ID with find_notes using the query "cid:{card_id}", then pass that note ID to gui_edit_note.',
    }
