"""Unit tests for ``@Tool(prefetch=...)``: the async step that runs on the
asyncio side before the main-thread hop.

The main-thread hop is emulated the way ``McpServer._call_main_thread`` +
``RequestProcessor`` behave: the handler from ``handler_registry`` runs, and
any exception crosses back as ``BridgeError(str(exc))``. A real ``FastMCP`` is
used where the client-visible error text matters.
"""
from __future__ import annotations

from typing import Any

import pytest

import anki_mcp_server  # noqa: F401 -- triggers vendor path setup (see conftest.py)

from mcp.server.fastmcp import FastMCP  # noqa: E402 -- after vendor path setup
from mcp.server.fastmcp.exceptions import ToolError  # noqa: E402
from anki_mcp_server.handler_registry import _handlers, execute  # noqa: E402
from anki_mcp_server.handler_wrappers import HandlerError, _error_handler  # noqa: E402
from anki_mcp_server.queue_bridge import BridgeError  # noqa: E402
from anki_mcp_server.tool_decorator import Tool, _make_mcp_tool, _registry  # noqa: E402


@pytest.fixture
def clean_registry():
    saved_tools = dict(_registry)
    saved_handlers = dict(_handlers)
    _registry.clear()
    _handlers.clear()
    yield
    _registry.clear()
    _registry.update(saved_tools)
    _handlers.clear()
    _handlers.update(saved_handlers)


class _Bridge:
    """Records main-thread hops and runs the registered handler, like the
    real bridge does (errors come back as BridgeError with the str)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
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


def _register(name: str, bridge: _Bridge) -> Any:
    mcp = _MockMCP()
    _make_mcp_tool(mcp, bridge, name, _registry[name])
    return mcp.registered[name]


class TestDefinition:
    def test_sync_prefetch_is_rejected(self, clean_registry) -> None:
        def not_async(arguments, call_main_thread):
            return arguments

        with pytest.raises(ValueError, match="prefetch must be an async function"):
            Tool("t", "desc", title="T", prefetch=not_async)

    @pytest.mark.asyncio
    async def test_object_with_async_call_is_accepted(self, clean_registry) -> None:
        class Step:
            async def __call__(self, arguments, call_main_thread):
                return {"value": arguments["value"] + 1}

        @Tool("t", "desc", title="T", require_col=False, prefetch=Step())
        def handler(value: int) -> dict:
            return {"value": value}

        assert await _register("t", _Bridge())(value=1) == {"value": 2}

    def test_object_with_sync_call_is_rejected(self, clean_registry) -> None:
        class Step:
            def __call__(self, arguments, call_main_thread):
                return arguments

        with pytest.raises(ValueError, match="prefetch must be an async function"):
            Tool("t", "desc", title="T", prefetch=Step())

    def test_no_prefetch_by_default(self, clean_registry) -> None:
        @Tool("plain", "desc", title="Plain", require_col=False)
        def plain(value: int) -> dict:
            return {"value": value}

        assert _registry["plain"]["prefetch"] is None

    def test_schema_comes_from_the_handler(self, clean_registry) -> None:
        async def prefetch(arguments, call_main_thread):
            return arguments

        @Tool("t", "desc", title="T", require_col=False, prefetch=prefetch)
        def handler(value: int, label: str = "x") -> dict:
            return {}

        wrapper = _register("t", _Bridge())
        assert list(wrapper.__signature__.parameters) == ["value", "label"]


class TestDispatch:
    @pytest.mark.asyncio
    async def test_prefetch_runs_first_and_its_arguments_reach_the_handler(self, clean_registry) -> None:
        order: list[Any] = []

        async def prefetch(arguments, call_main_thread):
            order.append(("prefetch", dict(arguments)))
            return {**arguments, "value": arguments["value"] * 10}

        @Tool("t", "desc", title="T", require_col=False, prefetch=prefetch)
        def handler(value: int) -> dict:
            order.append(("handler", value))
            return {"value": value}

        bridge = _Bridge()
        result = await _register("t", bridge)(value=4)

        assert result == {"value": 40}
        assert order == [("prefetch", {"value": 4}), ("handler", 40)]
        assert bridge.calls == [("t", {"value": 40})]

    @pytest.mark.asyncio
    async def test_prefetch_can_hop_to_the_main_thread(self, clean_registry) -> None:
        from anki_mcp_server.handler_registry import register_handler

        register_handler("t.settings", lambda: {"factor": 3})

        async def prefetch(arguments, call_main_thread):
            settings = await call_main_thread("t.settings", {})
            return {"value": arguments["value"] * settings["factor"]}

        @Tool("t", "desc", title="T", require_col=False, prefetch=prefetch)
        def handler(value: int) -> dict:
            return {"value": value}

        bridge = _Bridge()
        assert await _register("t", bridge)(value=2) == {"value": 6}
        assert [name for name, _ in bridge.calls] == ["t.settings", "t"]

    @pytest.mark.asyncio
    async def test_handler_error_in_prefetch_has_the_handler_error_shape(self, clean_registry) -> None:
        called: list[str] = []
        error = HandlerError("Bad input", hint="Fix it", code="validation_error", url="u")

        async def prefetch(arguments, call_main_thread):
            raise error

        @Tool("t", "desc", title="T", require_col=False, prefetch=prefetch)
        def handler(value: int) -> dict:
            called.append("handler")
            return {}

        bridge = _Bridge()
        with pytest.raises(Exception) as from_prefetch:
            await _register("t", bridge)(value=1)

        def raising_handler() -> None:
            raise error

        with pytest.raises(Exception) as from_handler:
            _error_handler(raising_handler)()

        assert str(from_prefetch.value) == str(from_handler.value)
        assert str(from_prefetch.value) == (
            "[validation_error] Bad input (hint: Fix it) (context: {'url': 'u'})"
        )
        assert bridge.calls == []
        assert called == []

    @pytest.mark.asyncio
    async def test_bridge_error_from_a_hop_passes_through_unchanged(self, clean_registry) -> None:
        async def prefetch(arguments, call_main_thread):
            raise BridgeError("[collection_unavailable] Collection not available")

        @Tool("t", "desc", title="T", require_col=False, prefetch=prefetch)
        def handler(value: int) -> dict:
            return {}

        with pytest.raises(BridgeError, match=r"^\[collection_unavailable\] Collection not available$"):
            await _register("t", _Bridge())(value=1)

    @pytest.mark.asyncio
    async def test_client_sees_the_same_error_from_prefetch_and_handler(self, clean_registry) -> None:
        # Through a real FastMCP: the prefetch error and the identical error
        # raised by the main-thread handler reach the client as the same text.
        async def failing_prefetch(arguments, call_main_thread):
            raise HandlerError("Nope", hint="Try again", code="limit_exceeded")

        @Tool("pre", "desc", title="Pre", require_col=False, prefetch=failing_prefetch)
        def pre(value: int) -> dict:
            return {}

        @Tool("main", "desc", title="Main", require_col=False)
        def main(value: int) -> dict:
            raise HandlerError("Nope", hint="Try again", code="limit_exceeded")

        mcp = FastMCP("test")
        bridge = _Bridge()
        for name in ("pre", "main"):
            _make_mcp_tool(mcp, bridge, name, _registry[name])

        with pytest.raises(ToolError) as from_prefetch:
            await mcp.call_tool("pre", {"value": 1})
        with pytest.raises(ToolError) as from_handler:
            await mcp.call_tool("main", {"value": 1})

        suffix = ": [limit_exceeded] Nope (hint: Try again)"
        assert str(from_prefetch.value) == "Error executing tool pre" + suffix
        assert str(from_handler.value) == "Error executing tool main" + suffix
        assert [name for name, _ in bridge.calls] == ["main"]
