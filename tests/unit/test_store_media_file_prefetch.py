"""Unit tests for ``store_media_file``'s URL prefetch and its main-thread side.

Uses the real tool and helper modules (loaded through conftest.py's
``real_mcp`` bootstrap), their real wrapped handlers from
``handler_registry``, and the real wrapper ``_make_mcp_tool`` builds. The
main-thread hop is emulated like ``McpServer._call_main_thread`` +
``RequestProcessor`` (handler errors come back as ``BridgeError``), against a
fake ``mw``.
"""
from __future__ import annotations

import asyncio
import logging
import sys
import types
from typing import Any

import pytest

from anki_mcp_server.handler_registry import execute
from anki_mcp_server.media_download import (
    DownloadedMedia,
    DownloadLimits,
    DownloadSlots,
    MediaDownloadError,
)
from anki_mcp_server.media_validators import validate_media_url
from anki_mcp_server.queue_bridge import BridgeError

from .media_servers import (  # noqa: F401 -- serve is a fixture
    SERVER_HOLD,
    body,
    client_factory,
    serve,
    slow_first_byte,
    trickle,
    wait_until,
)

_HELPER = "anki_mcp_server.primitives.essential.tools._media_url_prefetch"


class _Media:
    def __init__(self) -> None:
        self.written: list[tuple[str, bytes]] = []

    def write_data(self, name: str, data: bytes) -> str:
        self.written.append((name, data))
        return name

    def dir(self) -> str:
        return "/media"


def _fake_mw(config: dict[str, Any], *, col_open: bool = True) -> Any:
    col = types.SimpleNamespace(db=object(), media=_Media()) if col_open else None
    return types.SimpleNamespace(
        col=col,
        addonManager=types.SimpleNamespace(getConfig=lambda _pkg: dict(config)),
        reset=lambda: None,
    )


class _Bridge:
    def __init__(self) -> None:
        self.calls: list[str] = []

    async def __call__(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append(name)
        try:
            return execute(name, arguments)
        except Exception as exc:
            raise BridgeError(str(exc)) from exc


class _MockMCP:
    def __init__(self) -> None:
        self.registered: dict[str, Any] = {}

    def tool(self, *, description, title=None, annotations=None):
        def decorator(fn):
            self.registered[fn.__name__] = fn
            return fn

        return decorator


@pytest.fixture
def helper(real_mcp) -> types.ModuleType:
    return sys.modules[_HELPER]


@pytest.fixture
def prefetch(real_mcp) -> Any:
    from anki_mcp_server.tool_decorator import _registry

    return _registry["store_media_file"]["prefetch"]


@pytest.fixture
def downloads(helper, monkeypatch) -> list[dict[str, Any]]:
    """Replace download_media with a recorder returning ``b"PNGDATA"``."""
    calls: list[dict[str, Any]] = []

    async def fake_download(url: str, **kwargs: Any) -> bytes:
        calls.append({"url": url, **kwargs})
        return b"PNGDATA"

    monkeypatch.setattr(helper, "download_media", fake_download)
    return calls


@pytest.fixture
def live_downloads(helper, monkeypatch) -> DownloadSlots:
    """Real downloads through the test HTTP client, with their own slots."""
    slots = DownloadSlots()
    monkeypatch.setattr(helper.download_url_source, "slots", slots)
    monkeypatch.setattr(helper.download_url_source, "client_factory", client_factory)
    return slots


@pytest.fixture
def tool_wrapper(real_mcp) -> Any:
    """The async function FastMCP would call for store_media_file."""
    from anki_mcp_server.tool_decorator import _make_mcp_tool, _registry

    def build(bridge: _Bridge) -> Any:
        mcp = _MockMCP()
        _make_mcp_tool(mcp, bridge, "store_media_file", _registry["store_media_file"])
        return mcp.registered["store_media_file"]

    return build


def _args(**overrides: Any) -> dict[str, Any]:
    args: dict[str, Any] = {"filename": "img.png", "data": None, "path": None, "url": None}
    args.update(overrides)
    return args


_LOOPBACK_CONFIG = {"media_allowed_hosts": ["127.0.0.1"]}


class TestPrefetch:
    @pytest.mark.asyncio
    async def test_non_url_sources_pass_through_without_a_hop(self, prefetch, downloads) -> None:
        bridge = _Bridge()
        args = _args(data="aGk=")
        assert await prefetch(args, bridge) == args
        assert bridge.calls == []
        assert downloads == []

    @pytest.mark.asyncio
    async def test_url_is_downloaded_with_the_main_thread_config(
        self, helper, prefetch, downloads, install_mw
    ) -> None:
        install_mw(_fake_mw({
            "media_allowed_hosts": ["nas.local"],
            "media_max_download_mb": 2,
            "media_download_timeout_seconds": 7,
        }))
        bridge = _Bridge()

        result = await prefetch(_args(url="https://example.com/a.png"), bridge)

        assert bridge.calls == [helper.SETTINGS_HANDLER]
        assert result == _args(url=DownloadedMedia(b"PNGDATA"))
        (call,) = downloads
        assert call["url"] == "https://example.com/a.png"
        assert call["limits"] == DownloadLimits(max_bytes=2 * 1024 * 1024, timeout_seconds=7.0)
        assert call["validate_url"].func is validate_media_url
        assert call["validate_url"].keywords == {"allowed_hosts": ["nas.local"]}
        assert call["slots"] is helper.download_url_source.slots
        assert call["client_factory"] is helper.download_url_source.client_factory

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "overrides, expected",
        [
            ({"filename": "notes.txt"}, "File type not allowed"),
            ({"data": "aGk="}, "got multiple"),
            ({"filename": "  "}, "Filename cannot be empty"),
        ],
        ids=["mime_type", "two_sources", "empty_filename"],
    )
    async def test_validation_runs_before_any_download(
        self, prefetch, downloads, install_mw, overrides, expected
    ) -> None:
        install_mw(_fake_mw({}))
        with pytest.raises(Exception, match=expected):
            await prefetch(_args(url="https://example.com/a.png", **overrides), _Bridge())
        assert downloads == []

    @pytest.mark.asyncio
    async def test_closed_collection_stops_before_downloading(
        self, prefetch, downloads, install_mw
    ) -> None:
        install_mw(_fake_mw({}, col_open=False))
        with pytest.raises(BridgeError, match="Collection not available"):
            await prefetch(_args(url="https://example.com/a.png"), _Bridge())
        assert downloads == []

    @pytest.mark.asyncio
    async def test_download_errors_carry_the_filename(
        self, helper, prefetch, install_mw, monkeypatch
    ) -> None:
        install_mw(_fake_mw({}))

        async def failing_download(url: str, **kwargs: Any) -> bytes:
            raise MediaDownloadError("HTTP error downloading file: 404 Not Found", url=url)

        monkeypatch.setattr(helper, "download_media", failing_download)
        with pytest.raises(Exception) as excinfo:
            await prefetch(_args(url="https://example.com/a.png"), _Bridge())
        assert str(excinfo.value) == (
            "HTTP error downloading file: 404 Not Found (context: "
            "{'url': 'https://example.com/a.png', 'filename': 'img.png'})"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url, expected",
        [
            ("ftp://example.com/a.png", "[validation_error] URL scheme 'ftp' is not allowed"),
            ("http://127.0.0.1\\@example.com/a.png", "[validation_error] Malformed or ambiguous URL"),
        ],
        ids=["scheme", "malformed"],
    )
    async def test_url_step_errors_carry_the_filename(
        self, prefetch, install_mw, live_downloads, url: str, expected: str
    ) -> None:
        # Raised by download_media before a worker slot is taken; they get
        # the same filename context as errors from the download itself.
        install_mw(_fake_mw({}))
        with pytest.raises(Exception) as excinfo:
            await prefetch(_args(url=url), _Bridge())
        text = str(excinfo.value)
        assert text.startswith(expected), text
        assert text.endswith("(context: {'filename': 'img.png'})"), text

    @pytest.mark.asyncio
    async def test_shared_validation_errors_are_unchanged(self, prefetch, install_mw, live_downloads) -> None:
        # The checks shared with the data/path sources keep their own shape.
        install_mw(_fake_mw({}))
        with pytest.raises(Exception) as excinfo:
            await prefetch(_args(filename="notes.txt", url="https://example.com/a.png"), _Bridge())
        assert str(excinfo.value) == (
            "[validation_error] File type not allowed for media import (hint: Only image, "
            "audio, and video files are allowed. Check the file extension and try again.) "
            "(context: {'filename': 'notes.txt'})"
        )


class TestThroughTheToolWrapper:
    """The real prefetch chained through ``_make_mcp_tool`` with real downloads."""

    @pytest.mark.asyncio
    async def test_url_is_downloaded_and_written(
        self, helper, serve, install_mw, live_downloads, tool_wrapper
    ) -> None:
        server = serve({"/img.png": body(b"PNGDATA")})
        mw = install_mw(_fake_mw(_LOOPBACK_CONFIG))
        bridge = _Bridge()

        result = await tool_wrapper(bridge)(**_args(url=server.url("/img.png")))

        assert result["details"]["source_type"] == "url"
        assert mw.col.media.written == [("img.png", b"PNGDATA")]
        assert bridge.calls == [helper.SETTINGS_HANDLER, "store_media_file"]
        assert await wait_until(lambda: live_downloads.in_flight == 0)

    @pytest.mark.asyncio
    async def test_cancelled_tool_call_never_writes(
        self, helper, serve, install_mw, live_downloads, tool_wrapper
    ) -> None:
        server = serve({"/silent": slow_first_byte})
        mw = install_mw(_fake_mw({**_LOOPBACK_CONFIG, "media_download_timeout_seconds": SERVER_HOLD}))
        bridge = _Bridge()

        task = asyncio.ensure_future(tool_wrapper(bridge)(**_args(url=server.url("/silent"))))
        assert await wait_until(lambda: len(server.requests) == 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert await wait_until(lambda: live_downloads.in_flight == 0)
        assert bridge.calls == [helper.SETTINGS_HANDLER]
        assert mw.col.media.written == []

    @pytest.mark.asyncio
    async def test_deadline_mid_download_never_writes(
        self, helper, serve, install_mw, live_downloads, tool_wrapper
    ) -> None:
        server = serve({"/slow": trickle})
        mw = install_mw(_fake_mw({**_LOOPBACK_CONFIG, "media_download_timeout_seconds": 0.5}))
        bridge = _Bridge()

        with pytest.raises(Exception, match=r"^\[limit_exceeded\] Download did not finish within 0.5 seconds"):
            await tool_wrapper(bridge)(**_args(url=server.url("/slow")))

        assert await wait_until(lambda: live_downloads.in_flight == 0)
        assert bridge.calls == [helper.SETTINGS_HANDLER]
        assert mw.col.media.written == []


_QUERY_SECRET = "SEKRET-QUERY-55d0"
_USER_SECRET = "SEKRET-PASS-2a7e"


class TestWrapperLogsCarryNoSecrets:
    """Through ``_make_mcp_tool``: the prefetch's ``_async_error_handler`` and
    ``_format_handler_error`` log calls must not leak the URL's secrets."""

    @staticmethod
    def _secret_url(server: Any, path: str) -> str:
        return (
            f"http://alice:{_USER_SECRET}@127.0.0.1:{server.port}{path}"
            f"?X-Amz-Signature={_QUERY_SECRET}"
        )

    @staticmethod
    def _assert_clean(records: list[logging.LogRecord]) -> None:
        ours = [r for r in records if r.name.startswith("anki_mcp_server")]
        assert ours, "expected add-on log records"
        for record in ours:
            text = record.getMessage() + (record.exc_text or "")
            assert _QUERY_SECRET not in text, text
            assert _USER_SECRET not in text, text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("path", ["/missing.png", "/slow"], ids=["http_error", "timeout"])
    async def test_failed_download(
        self, serve, install_mw, live_downloads, tool_wrapper, caplog, path: str
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="anki_mcp_server")
        server = serve({"/slow": trickle})
        mw = install_mw(_fake_mw({**_LOOPBACK_CONFIG, "media_download_timeout_seconds": 0.5}))

        with pytest.raises(Exception) as excinfo:
            await tool_wrapper(_Bridge())(**_args(url=self._secret_url(server, path)))

        assert await wait_until(lambda: live_downloads.in_flight == 0)
        assert any("Handler error" in r.getMessage() for r in caplog.records)
        self._assert_clean(caplog.records)
        assert _USER_SECRET not in str(excinfo.value)
        assert mw.col.media.written == []

    @pytest.mark.asyncio
    async def test_successful_download(
        self, serve, install_mw, live_downloads, tool_wrapper, caplog
    ) -> None:
        caplog.set_level(logging.DEBUG, logger="anki_mcp_server")
        server = serve({"/img.png": body(b"PNGDATA")})
        mw = install_mw(_fake_mw(_LOOPBACK_CONFIG))

        await tool_wrapper(_Bridge())(**_args(url=self._secret_url(server, "/img.png")))

        assert mw.col.media.written == [("img.png", b"PNGDATA")]
        self._assert_clean(caplog.records)


class TestMainThreadHandler:
    def test_downloaded_bytes_are_written(self, real_mcp, install_mw) -> None:
        mw = install_mw(_fake_mw({}))
        result = execute(
            "store_media_file", _args(url=DownloadedMedia(b"PNGDATA"))
        )
        assert mw.col.media.written == [("img.png", b"PNGDATA")]
        assert result["size"] == 7
        assert result["details"]["source_type"] == "url"

    def test_a_url_string_is_never_downloaded_on_the_main_thread(self, real_mcp, install_mw) -> None:
        mw = install_mw(_fake_mw({}))
        with pytest.raises(Exception, match="not downloaded before reaching the main thread"):
            execute("store_media_file", _args(url="https://example.com/a.png"))
        assert mw.col.media.written == []

    def test_empty_download_is_rejected(self, real_mcp, install_mw) -> None:
        mw = install_mw(_fake_mw({}))
        with pytest.raises(Exception, match="File data is empty"):
            execute("store_media_file", _args(url=DownloadedMedia(b"")))
        assert mw.col.media.written == []
