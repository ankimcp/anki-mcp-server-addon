"""Deferred server startup is opt-in and safe across profile changes."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import anki_mcp_server as addon
from anki_mcp_server.config import Config

_ADDON_DIR = Path(__file__).resolve().parents[2] / "anki_mcp_server"


@pytest.fixture()
def profile_open(monkeypatch):
    calls: list[str] = []
    timers: list[tuple[int, object, bool]] = []
    # _on_profile_opened assigns these globals; restore them afterwards.
    monkeypatch.setattr(addon, "_config_manager", addon._config_manager)
    monkeypatch.setattr(addon, "_connection_manager", addon._connection_manager)

    config = {"value": Config()}
    config_manager = MagicMock()
    config_manager.load.side_effect = lambda: config["value"]
    monkeypatch.setattr(addon, "ConfigManager", lambda _pkg: config_manager)

    connection_manager = MagicMock()
    connection_manager.start.side_effect = lambda: calls.append("start")
    monkeypatch.setattr(addon, "ConnectionManager", lambda _cfg: connection_manager)

    monkeypatch.setattr(addon, "validate_disabled_tools", lambda _entries: [])
    monkeypatch.setattr(
        addon,
        "_show_startup_warnings",
        lambda warnings: calls.append(f"dialog:{len(warnings)}"),
    )

    mw = MagicMock()
    mw.pm.profile = object()
    mw.col = object()
    mw.progress.single_shot.side_effect = (
        lambda ms, func, requires_collection=True: timers.append(
            (ms, func, requires_collection)
        )
    )
    monkeypatch.setattr(addon, "mw", mw)

    return calls, timers, mw, config


def test_defer_startup_config_default_and_round_trip():
    shipped = json.loads((_ADDON_DIR / "config.json").read_text())

    assert Config().defer_startup is False
    assert shipped["defer_startup"] is False
    assert Config.from_dict({"defer_startup": True}).defer_startup is True
    assert Config(defer_startup=True).to_dict()["defer_startup"] is True


def test_default_starts_immediately(profile_open):
    calls, timers, _, _ = profile_open

    addon._on_profile_opened()

    assert calls == ["start"]
    assert timers == []


def test_deferred_start_waits_for_timer(profile_open):
    calls, timers, _, config = profile_open
    config["value"] = Config(defer_startup=True)

    addon._on_profile_opened()

    assert calls == []
    assert len(timers) == 1
    ms, func, requires_collection = timers[0]
    assert ms == addon._DEFERRED_START_DELAY_MS == 500
    assert requires_collection is False

    func()
    assert calls == ["start"]


def test_deferred_warning_dialog_queued_after_start(profile_open, monkeypatch):
    calls, timers, _, config = profile_open
    config["value"] = Config(defer_startup=True)
    monkeypatch.setattr(
        addon, "validate_disabled_tools", lambda _entries: ["config warning"]
    )

    addon._on_profile_opened()

    assert calls == []
    assert len(timers) == 1

    _, start, _ = timers[0]
    start()
    assert calls == ["start"]
    assert len(timers) == 2
    ms, show_warnings, requires_collection = timers[1]
    assert ms == 0
    assert requires_collection is False

    show_warnings()
    assert calls == ["start", "dialog:1"]


@pytest.mark.parametrize("change", ["profile_closed", "manager_replaced", "profile_changed"])
def test_deferred_start_ignores_stale_profile(profile_open, change):
    calls, timers, mw, config = profile_open
    config["value"] = Config(defer_startup=True)

    addon._on_profile_opened()
    _, start, _ = timers[0]

    if change == "profile_closed":
        mw.col = None
    elif change == "manager_replaced":
        addon._connection_manager = MagicMock()
    else:
        mw.pm.profile = object()

    start()

    assert calls == []
    assert len(timers) == 1


def test_deferred_invalid_config_skips_start_and_warns(profile_open, monkeypatch):
    calls, timers, _, config = profile_open
    config["value"] = Config(defer_startup=True, http_port=0)
    monkeypatch.setattr(
        addon, "validate_disabled_tools", lambda _entries: ["config warning"]
    )

    addon._on_profile_opened()

    assert calls == []
    assert len(timers) == 1
    ms, show_warnings, requires_collection = timers[0]
    assert ms == 0
    assert requires_collection is False

    show_warnings()
    assert calls == ["dialog:1"]
