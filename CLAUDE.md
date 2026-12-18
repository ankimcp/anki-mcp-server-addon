# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Quick Reference

```bash
./package.sh                    # Build .ankiaddon package (needs the build Python as python3, or PYTHON=...)
make build                      # Same, but looks for the build Python itself (`python<version>` on PATH, then uv)
make e2e                        # Full E2E cycle: regular (port 3141) + filtered (port 3142)
make e2e-full                   # Regular tests only: build → Docker → test → teardown
make e2e-up                     # Build addon + start headless Anki container (port 3141)
make e2e-test                   # Run E2E tests (excludes test_tool_filtering_e2e.py, test_gui_review_session.py and test_gui_select_card_browser_open.py)
make e2e-down                   # Stop container
make e2e-debug                  # Start container and keep it running (VNC at localhost:5900)
make e2e-logs                   # Follow container logs (-f, interactive only — never in CI)
make e2e-logs-dump              # Dump last 2000 lines of container logs and exit (CI-safe)
make e2e-filtered               # Filtered tests only: build → Docker (port 3142) → test → teardown
make e2e-filtered-up            # Start filtered container (docker-compose.filtered.yml)
make e2e-filtered-test          # Run test_tool_filtering_e2e.py + test_model_fields_remove.py + test_gui_review_session.py + test_gui_select_card_browser_open.py against port 3142
make e2e-filtered-down          # Stop filtered container
make e2e-filtered-logs-dump     # Dump last 2000 lines of filtered container logs and exit (CI-safe)
make e2e INSPECTOR_VERSION=latest       # Same cycle against the newest MCP Inspector (nightly canary does this)
pytest tests/e2e/ -v --ignore=tests/e2e/test_tool_filtering_e2e.py --ignore=tests/e2e/test_gui_review_session.py --ignore=tests/e2e/test_gui_select_card_browser_open.py  # Run tests directly
pytest tests/e2e/test_note_tools.py -v  # Run a single test file
pytest tests/unit/ -v                   # Run unit tests (tunnel in-memory transport)
```

## Project Overview

Anki addon that runs an MCP server inside Anki, exposing collection operations to AI assistants. Supports two independent transports: local HTTP (FastMCP + uvicorn) and remote tunnel (WebSocket relay to a public HTTPS URL).

- **Package**: `anki_mcp_server.ankiaddon`
- **Default Port**: 3141 (HTTP)
- **License**: AGPL-3.0-or-later

## Architecture

### Threading Model

```
┌──────────────────┐    ┌───────────────────────────────┐
│  AI Client (HTTP)│    │  AI Client (remote, via tunnel)│
└────────┬─────────┘    └──────────────┬────────────────┘
         │                             │
         ▼                             ▼
┌─────────────────────────────────────────────────────────┐
│    Background Thread (single asyncio event loop)        │
│                                                         │
│  HTTP path:                  Tunnel path:               │
│  uvicorn → StreamableHTTP    WebSocket → InMemoryTransport│
│       ↘                           ↙                     │
│         Server.run() (shared FastMCP)                   │
│         Tool handlers bridge to main thread              │
└───────────────────────┬─────────────────────────────────┘
                        │
                        │ queue.Queue (thread-safe)
                        ▼
┌─────────────────────────────────────────┐
│        QueueBridge                      │
│  - request_queue                        │
│  - response_queue                       │
└───────────────┬─────────────────────────┘
                │
                ▼
┌─────────────────────────────────────────┐
│     Qt Main Thread                      │
│  - Event-driven drain (run_on_main)     │
│  - RequestProcessor                     │
│  - Access to mw.col (safe here)         │
└─────────────────────────────────────────┘
```

**Key Principle**: Never access `mw.col` from background threads. All Anki operations must go through the queue bridge to execute on the main Qt thread.

Both HTTP and tunnel transports share the same `Server` object (same handlers, same tools). Each runs its own `Server.run()` with separate streams and session state. Either can be enabled/disabled independently.

A tool handler that reaches `mw.taskman.run_in_background` (e.g. via an async CollectionOp) can trigger a nested `RequestProcessor` drain mid-handler: `run_in_background`, when called from the main thread, synchronously flushes any `run_on_main` closures already queued before it returns — including a drain closure for a second MCP request that arrived while the first was still being handled. A `_draining` re-entrancy guard makes that nested drain call a safe no-op so the outer drain loop handles the queued request instead — see `request_processor.py`'s `_process_pending()` docstring for the full mechanics.

### Core Files

```
anki_mcp_server/
├── __init__.py              # Entry point, vendor path setup, lifecycle hooks
├── connection_manager.py    # Manages MCP server + tunnel lifecycle
├── config.py                # Configuration from Anki's addon config
├── credentials.py           # OAuth credentials file I/O (user_files/credentials.json)
├── mcp_server.py            # FastMCP server in background thread (HTTP via uvicorn)
├── queue_bridge.py          # Thread-safe request/response queue
├── request_processor.py     # Main thread handler dispatcher
├── handler_registry.py      # Maps handler names to functions
├── handler_wrappers.py      # Shared wrappers: _error_handler, _require_col, HandlerError
├── tool_decorator.py        # @Tool decorator implementation
├── resource_decorator.py    # @Resource decorator implementation
├── prompt_decorator.py      # @Prompt decorator implementation
├── dependency_loader.py     # Runtime pydantic_core download from PyPI
├── native_cache_cleanup.py  # Relocate/clean the out-of-folder native cache on uninstall + update
├── media_validators.py      # Path traversal / SSRF guards for media tools
├── media_download.py        # Bounded URL download (Anki's HttpClient) off the main thread
│                            # (its prefetch glue: primitives/essential/tools/_media_url_prefetch.py)
├── tunnel/
│   ├── __init__.py              # Package marker
│   ├── protocol.py              # Close codes, message types, constants (pure data, no I/O)
│   ├── auth.py                  # OAuth 2.0 Device Flow client (async HTTP via httpx)
│   ├── client.py                # Single WebSocket connection lifecycle (no retry)
│   ├── reconnect.py             # Retry/backoff wrapper around client
│   ├── tls.py                   # Fresh OS-trust-store SSLContext per call (stdlib-only)
│   ├── proxy.py                 # tunnel_proxy setting + per-attempt route decision (stdlib-only)
│   ├── in_memory_transport.py   # Feeds JSON-RPC into Server.run() via anyio streams
│   ├── log.py                   # Thread-safe ring buffer with Qt signal
│   ├── login_failure.py         # Login-failure log level + user text (no Qt)
│   └── ui/
│       ├── login_dialog.py      # Qt device flow dialog (user code + browser button)
│       ├── settings_section.py  # Tunnel status/controls in settings dialog
│       └── toolbar_indicator.py # Persistent "● AnkiMCP" dot in Anki's top toolbar
└── primitives/
    ├── tools.py             # Triggers auto-discovery of tool modules
    ├── resources.py         # Triggers auto-discovery of resource modules
    ├── prompts.py           # Explicit imports of prompt modules (no auto-discovery)
    ├── essential/
    │   ├── tools/           # Core tools: sync, notes, decks, models, media, FSRS, cards
    │   │   ├── *_tool.py         # Single-file tools (auto-discovered)
    │   │   ├── _fsrs_helpers.py  # _ prefix = helper (imported, registers no tool)
    │   │   ├── card_management/  # Domain folder: card_* tools (card_bury, card_forget, ...)
    │   │   │   ├── __init__.py          # Imports every card_*_tool module
    │   │   │   ├── card_bury_tool.py    # One @Tool per file, flat params
    │   │   │   └── actions/             # Shared impls (bury_impl, ...)
    │   │   ├── tag_management/  # Domain folder: tag_* tools
    │   │   │   ├── __init__.py
    │   │   │   ├── tag_add_tool.py ...
    │   │   │   └── actions/
    │   │   ├── filtered_deck/   # Domain folder: filtered_deck_* tools
    │   │   │   ├── __init__.py
    │   │   │   ├── filtered_deck_upsert_tool.py ...
    │   │   │   └── actions/
    │   │   └── model_fields/    # Domain folder: model_field_* tools
    │   │       ├── __init__.py
    │   │       ├── model_field_add_tool.py ...
    │   │       └── actions/
    │   ├── resources/       # system_info, query_syntax, schema, stats, fsrs_config
    │   └── prompts/         # review_session, twenty_rules
    └── gui/tools/           # UI tools: browse, add_cards, edit_note, etc.
```

**Vendored Dependencies**: Located in `vendor/shared/`. The `__init__.py` prepends vendor path to `sys.path` at startup. On load, `_check_vendor_conflicts()` warns if any vendored packages (mcp, pydantic, starlette, uvicorn, etc.) are already in `sys.modules` from other addons — helps debug compatibility issues.

**Build (`package.sh`)**: Downloads wheels with `--python-version 313 --only-binary=:all:` (Anki 25.07's Python). That flag only selects wheel tags — pip still evaluates dependency environment markers against the **host** interpreter running it, which is why the build host itself must be Python 3.13 (see "Build Python" below). Deliberately **excludes `pydantic_core`** from the bundle — it has platform-specific binaries and is instead lazy-loaded at runtime via `dependency_loader.py`. If modifying the build, keep this exclusion intact.

**Keeping vendor lists in sync**: `requirements.txt` is the **vendoring source of truth** — `package.sh` runs `pip download -r requirements.txt`, so its top-level entries (plus transitive deps) are exactly what gets bundled. The `mcp>=1.27.0,<2` ceiling there pins the addon to the v1 MCP SDK (v2 is a breaking rewrite). When adding or removing a vendored dependency, update **both** `requirements.txt` (controls what gets downloaded/bundled) **and** `_VENDOR_PACKAGES` in `__init__.py` (controls conflict detection at startup). They must stay in sync.

**Build Python**: `.github/build-python-version` (`3.13`, the Python Anki 25.07+ ships) is the single source of truth for the interpreter that runs `package.sh`. Every workflow job that builds a package reads it via `setup-python`'s `python-version-file`, and `package.sh` aborts on any other version (override the interpreter with `PYTHON=...`, or run `uv run --python 3.13 ./package.sh`). `make build` (and every `make` target that builds) finds the interpreter itself and passes it as `PYTHON`: a non-empty `PYTHON` wins, else `python<version>` on PATH, else `uv python find --system --no-python-downloads <version>` (`--system` so a `.venv` without pip is never picked), else it passes nothing and `package.sh` prints its error; plain `./package.sh` does no lookup. Why it matters: anyio 4.16.0 declares `typing_extensions>=4.16.0; python_version < "3.15"`; on a 3.15 host that marker is false, the `typing-extensions<4.15` ceiling never conflicts, and pip vendors an anyio that imports `sentinel` — which Anki 25.07–26.05's preloaded `typing_extensions` lacks. That is exactly how 0.41.0 shipped broken: the `release` job used `'3.x'`. `tests/unit/test_version_consistency.py` fails if a package-building job uses a literal `python-version:`.

### Decorator Patterns

All MCP primitives use decorator-based registration. At import time, decorators automatically:
1. Wrap functions with error handling and collection checks
2. Register handlers for main-thread dispatch
3. Store metadata for MCP registration at server startup

#### @Tool Decorator

```python
# primitives/essential/tools/my_tool.py
from ....tool_decorator import Tool
from ....handler_wrappers import HandlerError

@Tool(
    "my_tool",                    # Tool name exposed to MCP clients
    "Description for AI",         # Shown to AI to understand usage
    title="My Tool",              # Required: human-readable title shown by MCP clients
    write=True,                   # Set True for operations that modify collection
)
def my_tool(arg: str) -> dict[str, Any]:
    from aqt import mw
    # Runs on Qt main thread - safe to access mw.col
    if not arg:
        raise HandlerError("Invalid arg", hint="Provide a non-empty string")
    return {"status": "success"}
```

Options:
- `title="..."` (**required**, keyword-only): Human-readable title, Title Case (`"Add Note"`, `"Get FSRS Parameters"`). Empty/whitespace → `ValueError` at import time. Sent both as the Tool's top-level `title` and as `ToolAnnotations.title` so old and new clients see it.
- `write=True`: Marks the tool as mutating the collection. Drives the MCP `readOnlyHint` (`readOnlyHint = not write`) — so a tool that mutates the collection must be `write=True`; if an immediate `mw.reset()` would be wrong (it refreshes the UI itself, like `gui_undo`/`gui_answer_card`, or only starts a background job, like `sync`), add `refresh_ui=False`. It is also the `destructive` precondition, and gates `_write_lock`, which — when `refresh_ui` is also true — calls `mw.reset()` after the handler runs, on success or error, so open deck browser/overview/reviewer screens refresh (`maybeReset` is an obsolete no-op in current Anki; `requireReset` prints a deprecation notice plus a full stack trace before calling `mw.reset()` anyway, so neither is used here)
- `refresh_ui=True` (default): Only meaningful when `write=True`. Set `False` for a tool that already refreshes Anki's UI itself (e.g. `gui_answer_card`, whose reviewer op is its own async `CollectionOp`) — an extra `mw.reset()` there would race it.
- `require_col=True` (default): Checks collection is open before running
- `destructive=True`: Hides the tool from MCP clients unless the operator opts in via `enabled_destructive_tools` config (see "Tool Filtering"). Requires `write=True` — `ValueError` at import time otherwise.
- `opt_in=True`: Hides the tool from MCP clients unless the operator opts in via `enabled_opt_in_tools` config (see "Tool Filtering"). Does not require `write=True` — unlike `destructive`, this is for tools that are opt-in for reasons other than being dangerous.
- `destructive_hint=None` (default): The MCP `destructiveHint`. For `write=True` tools `None` resolves to `True` — conservative. Set `False` only when the write is reversible and loses no data (`add_note`, `add_notes`, `create_deck`, `create_model`, `store_media_file`, `tag_add`, `card_bury`, `card_unbury`, `card_suspend`, `card_unsuspend`, `card_set_flag`, `card_change_deck`, `filtered_deck_empty`, `filtered_deck_rebuild`). Leave it `True` when the tool deletes, overwrites or irreversibly changes data, or forces a full AnkiWeb sync (a schema change overwrites the other devices) (`model_field_add` / `_reposition` / `_remove`; `model_field_rename` doesn't dirty the schema but is kept `True` too). Passing any value on a `write=False` tool is a `ValueError`; read-only tools always send `destructiveHint: false` on the wire (the registry still stores `None` for them), so every tool carries explicit boolean `readOnlyHint`, `destructiveHint` and `openWorldHint` — plugin-directory scanners (e.g. OpenAI's) flag tools missing any of the three.
- `idempotent_hint=None` (default): The MCP `idempotentHint`. `None` omits it on the wire (MCP then assumes `False`). Set `True` only on write tools where repeating the same call with the same arguments has no further effect (`create_deck`, `delete_deck`, `update_deck_description`, `delete_notes`, `delete_media_file`, `set_fsrs_params`, `card_change_deck`, `card_bury`, `card_unbury`, `card_suspend`, `card_unsuspend`, `card_set_flag`, `tag_add`, `tag_remove`, `tag_replace`, `tag_clear_unused`, `tag_batch`, `filtered_deck_empty`, `filtered_deck_delete`, and the four `model_field_*` tools). A repeat call that fails with no state change (e.g. `filtered_deck_delete` or `delete_deck` on a deck that's already gone) still counts as idempotent. Not on tools with a random or position-dependent result (`card_reposition`, `card_set_due_date`, `card_forget`, `filtered_deck_upsert`, `filtered_deck_rebuild`), nor on the `old_str`/`new_str` patch-mode tools (`update_note_fields`, `update_model_styling`, `update_model_templates`): a repeat patch call can re-apply the edit. Passing any value on a `write=False` tool is a `ValueError`; read-only tools omit `idempotentHint` on the wire.
- `open_world_hint=False` (default): The MCP `openWorldHint`. MCP's own default is `True`, which is wrong for a local-collection server, so it's always sent explicitly. Only `sync` (AnkiWeb) and `store_media_file` (URL fetches) set `True`.
- `prefetch=None` (default): an `async def prefetch(arguments, call_main_thread) -> dict` that `_make_mcp_tool`'s wrapper awaits on the asyncio side BEFORE the main-thread hop; whatever dict it returns is what the handler receives (the MCP schema still comes from the handler's signature). For blocking I/O that must not run on the Qt thread. It must never touch `mw`/`mw.col`; it may hop to the main thread itself through `call_main_thread` (e.g. a non-tool handler registered with `register_handler`). It is wrapped in `_async_error_handler`, so a `HandlerError` raised in it reaches the client in exactly the shape `_error_handler` gives a handler error, and the handler is not called; a `BridgeError` from a hop passes through unchanged. Must be a coroutine function or an object with an async `__call__` (`ValueError` at import time otherwise). Only `store_media_file` uses it (URL download, see "Media Security Boundary").

**`destructive` vs `destructive_hint`** — separate concepts, don't conflate them. `destructive=True` is an operator-facing visibility gate (hidden unless opted in via `enabled_destructive_tools`) reserved for a few high-risk primitives. `destructive_hint` is the client-facing MCP annotation covering any write that deletes, overwrites, irreversibly changes data or forces a full sync — reversible, no-data-loss writes get `False`. `destructive=True` with `destructive_hint=False` is a contradiction → `ValueError`.

#### @Resource Decorator

```python
# primitives/essential/resources/my_resource.py
from ....resource_decorator import Resource

@Resource(
    "anki://deck/{deck_id}/stats",  # URI with template variables
    "Get statistics for a deck",
    name="deck_stats",               # Handler name (required, explicit)
    title="Deck Statistics",         # Human-readable title (optional)
)
def deck_stats(deck_id: str) -> dict[str, Any]:
    # deck_id extracted from URI template
    from aqt import mw
    return {"cards": 100}
```

Resources are read-only - no `write` option. URI template variables become function parameters.

#### @Prompt Decorator

```python
# primitives/essential/prompts/my_prompt.py
from ....prompt_decorator import Prompt

@Prompt("review_tips", "Tips for effective review")
def review_tips(deck_name: str = "Default") -> str:
    return f"When reviewing {deck_name}, focus on..."
```

Prompts don't access `mw.col` - they just generate text templates.

#### Tool Groups (Domain Subpackages)

Every tool is one `@Tool` with flat, `Annotated[..., Field(description=...)]` params — there are no multi-action dispatchers (no `params` wrapper, no discriminated union). Related tools share a `<domain>_` name prefix so they sort together in a client's tool list (`card_*`, `tag_*`, `filtered_deck_*`, `model_field_*`, like the existing `gui_*`), and live in a domain subpackage:

```
primitives/essential/tools/card_management/
├── __init__.py              # Imports every *_tool module and lists them in __all__
├── card_bury_tool.py        # @Tool("card_bury", ...) -- validation + impl call
├── card_unbury_tool.py
└── actions/
    ├── bury.py              # bury_impl()
    └── unbury.py            # unbury_impl()
```

Each tool file owns its own description, annotations and input validation, and calls the shared `_impl()` in `actions/`. The directory names (`card_management/`, `tag_management/`, `filtered_deck/`, `model_fields/`) are historical; they are domain folders now, not tools.

**Retired names / config aliases**: `card_management`, `tag_management`, `filtered_deck` and `model_fields` used to be multi-action dispatchers; 0.40.0 split them into one tool per action. `TOOL_ALIASES` in `tool_decorator.py` keeps old config entries working with a deprecation warning (startup dialog on every profile open, console once per process): `"card_management:bury"` behaves exactly like `"card_bury"` in every list, and a bare `"card_management"` in `disabled_tools` disables the whole group. In `enabled_destructive_tools` / `enabled_opt_in_tools` a bare old name opts in nothing (a whole-tool entry never opted in gated actions — expanding `"model_fields"` would silently reveal `model_field_remove`). The alias table is the only meaning a `"tool:action"` entry still has; any other one warns and matches nothing.

**Imports**: `pkgutil.walk_packages` in `primitives/essential/tools/__init__.py` imports every submodule (including `_`-prefixed helpers, which simply register nothing), so the subpackage `__init__.py` import list is belt-and-braces — keep it in sync anyway.

### Error Handling

Use `HandlerError` for structured errors with actionable hints:

```python
from ....handler_wrappers import HandlerError

raise HandlerError(
    "Deck not found",
    hint="Check spelling or use list_decks to see available decks",
    deck_name="Spansh"  # Extra context passed as kwargs
)
```

### Tunnel Architecture

The tunnel provides remote access to the MCP server via a public HTTPS URL, allowing AI clients that cannot reach `localhost` (e.g., Claude Desktop on a different machine, mobile clients) to connect.

#### How It Works

The tunnel client connects to a WebSocket relay server (SaaS). The relay assigns a public HTTPS URL. When an AI client sends an MCP request to that URL, the relay forwards it over WebSocket to the addon, which processes it via an in-memory transport directly into FastMCP and sends the response back.

```
AI Client (remote)
    → HTTPS request to public URL
    → Tunnel relay server (WebSocket)
    → TunnelClient._handle_request()
    → InMemoryTransport.handle_request(json_rpc_body)
    → Server.run() → FastMCP handlers → QueueBridge → Qt main thread
    → Response flows back the same path
```

#### In-Memory Transport

The tunnel does NOT proxy through HTTP. Instead, `in_memory_transport.py` feeds JSON-RPC strings directly into the MCP SDK's `Server.run()` via anyio memory streams. This makes the tunnel a first-class transport peer to HTTP, not a proxy layer.

Key details:
- Uses raw `anyio.create_memory_object_stream[SessionMessage | Exception](1)` (not the SDK's context manager helper)
- Runs `Server.run(stateless=True)` — skips MCP initialize handshake since the remote client drives initialization through the relay
- Matches responses to requests by JSON-RPC `id` via `asyncio.Future`
- Notifications (no `id`) and client-sent responses/error-responses are forwarded fire-and-forget and never register a future: `handle_request` returns `None` and `client.py` replies `202` with `headers: {}` and no `body` (Streamable HTTP "Sending Messages to the Server"), as it does for an empty inbound body; requests return the serialized response string and get `200` + `application/json`
- One fresh `InMemoryTransport` per connection attempt (clean session on reconnect)

#### Threading

The tunnel runs on the **same asyncio event loop** as HTTP (the background thread in `mcp_server.py`). Both HTTP and tunnel share one `Server` object (via `FastMCP._mcp_server`). Each transport runs its own `Server.run()` with independent streams — no cross-contamination. When `http_enabled=False`, or HTTP fails to start (see "Port Already in Use"), the asyncio loop stays alive via an `asyncio.Event` wait instead of uvicorn.

#### Module Responsibilities

Each tunnel module has a single responsibility. Dependencies flow one direction (downward). UI is never imported by core tunnel logic.

- `protocol.py` — pure data types and constants (close codes, message TypedDicts, timeouts), plus the pure relay-URL check `parse_tunnel_server_url` (the single decider of whether `tunnel_server_url` is usable; `auth.py` and `ConnectionManager` both go through it). Zero I/O, zero state.
- `credentials.py` — credential file I/O only (addon-owned `user_files/credentials.json`). No auth, no network. Lives at `anki_mcp_server/credentials.py` (not in tunnel/) since it's used across the main addon.
- `auth.py` — async OAuth Device Flow HTTP calls via httpx. No WebSocket, no file I/O. `_post` and the public methods (`request_device_code`, `poll_for_token`, `refresh_token`) raise only `AuthError` for any server response (non-object JSON, mistyped fields and non-string `error` values included); `error_code` is a `str` or `None`.
- `client.py` — single WebSocket connection lifecycle. Receives tunnel requests, proxies via `InMemoryTransport`, handles ping/pong. No retry logic.
- `reconnect.py` — retry/backoff wrapper around `TunnelClient`. Creates a fresh client + transport per attempt. This is the main entry point callers use.
- `tls.py` — builds a fresh OS-trust-store `SSLContext` for `auth.py` and `client.py`, and holds the shared certificate-failure detection and message (see "TLS Trust"). Stdlib-only, imports no other add-on module; its only state is the set of `SSL_CERT_FILE` paths already warned about (never a context).
- `proxy.py` — the one place that decides how a tunnel connection is routed: parses/validates `tunnel_proxy` (`parse_tunnel_proxy`, `validate_tunnel_proxy`), picks a route (`decide_route` pure, `resolve_route` reads `urllib.request.getproxies`/`proxy_bypass` at call time) and masks proxy credentials (`mask_proxy_url`, `mask_url_credentials`). Stdlib-only, no I/O beyond those lookups. `client.py` (websockets `proxy=`) and `auth.py` (httpx) are its two consumers and never decide a route themselves.
- `in_memory_transport.py` — feeds JSON-RPC into `Server.run()` via anyio memory streams.
- `log.py` — thread-safe ring buffer with Qt signal for cross-thread UI updates.
- `login_failure.py` — decides the log level and user-visible text of a login failure. No Qt, no I/O beyond logging.
- `ui/login_dialog.py` — Qt device flow dialog (user code + "Open Browser" button). Genuine failures are logged through `login_failure.py`: an `AuthError` at WARNING with its `__cause__` chain, anything else at ERROR (user text `Unexpected error: <Type>: <msg>`); expected endings (expired code, access denied) are logged at INFO without a traceback; a user cancel is not logged. Any exception escaping the worker is reported through `login_failed` (at most once per run) instead of leaving the dialog on "Requesting login code...". The dialog also writes the failure to the tunnel log panel when it is given the `TunnelLog` (`settings_section.py` passes it).
- `ui/settings_section.py` — tunnel status/controls in the settings dialog. Its log panel wraps long lines (word boundary, else anywhere) so an actionable message is never cut off, and a recent error entry (itself the newest or followed by at most 2 short lines, e.g. `Reconnecting`) that would be scrolled off the top is kept at its first line instead of following the bottom — decided from a zero-delay timer so it sees the finished layout; Copy Log still copies the unwrapped text.
- `ui/toolbar_indicator.py` — always-present `● AnkiMCP` item in Anki's top toolbar; its dot color reflects tunnel state (grey=idle, amber=connecting/reconnecting, green=connected), clicking opens the settings dialog. Like `settings_section.py`, it derives state by polling `ConnectionManager` on a 1-second `QTimer` (the established state channel) rather than a Qt signal — this keeps core tunnel modules UI-free. Gated by the `show_toolbar_indicator` config field.

#### TLS Trust

Login/refresh HTTP (`verify=` in `auth.py`) and the `wss://` websocket (`ssl=` in `client.py`) each get a fresh OS-trust-store context from `tunnel/tls.py` per call. `SSL_CERT_FILE` is honoured, and a file that can't be loaded is skipped (WARNING once per path, then DEBUG). Under truststore on macOS/Windows its CAs are added on top of the OS store. Where OpenSSL verifies (Linux, or Python without truststore) OpenSSL itself already uses `SSL_CERT_FILE` in place of its default CA file, so an unreadable one *can* still fail later as a normal certificate-verify error — OpenSSL's default CA directory (e.g. `/etc/ssl/certs`) or, on Windows without truststore, the system store may still make verification succeed. Never remove `verify=`: httpx's default reads `SSL_CERT_FILE` or certifi's `cacert.pem` in the client constructor, and an unreadable file there broke login with a bare `[Errno 13]`. `ssl=` is passed so both transports share one factory (same warning/error reporting), not because websockets' default was broken. For an `https://`-scheme proxy the same factory also supplies the proxy hop's context (`httpx.Proxy(ssl_context=...)` in `auth.py`, `proxy_ssl=` in `client.py`).

**Certificate failures**: `tls.find_certificate_error` detects one by CLASS (`ssl.SSLCertVerificationError` anywhere in the `__cause__`/`__context__` chain — httpx and websockets wrap it), never by message text, and `tls.certificate_failure_message` builds the one plain-language text both transports show (`A security certificate could not be verified while connecting to <host> (<clean reason>).`, the masked route text from `ProxyRoute.proxied_display()` when proxied, and a hint covering inspection by a proxy/antivirus/company network OR a wrong system clock, with the trust-the-root-CA / `SSL_CERT_FILE` / restart advice scoped to the inspection case; it says where the connection was going, never whose certificate failed — through an `https://` proxy or under interception it may not be the server's). `tls.py` stays free of add-on imports: callers pass the already-masked route text. `auth.py` raises `CertificateVerificationError` (an `AuthError` subclass, `error_code` stays `None`) and `client.py` raises `TunnelCertificateError` (a `TunnelConnectionError` subclass), each chained from the ssl error alone so no wrapping library text (which may quote a proxy URL) is carried. The tunnel keeps retrying with the normal backoff; `reconnect.py` reports it through its own optional `on_certificate_error(message)` callback (plumbed like `on_route`: `ConnectionManager` -> `McpServer.start_tunnel` -> `TunnelReconnectManager`), never through `on_error`, which also carries relay-sent codes — so a server-sent `certificate_error` code can only ever render as `Server error [...]`. `reconnect.py` writes the one log record (message plus `repr` of the underlying ssl error, which keeps the raw OpenSSL/OS text); `ConnectionManager` only writes the panel line `Certificate error: <message>`. An exhausted run ends `... exhausted (last error: certificate could not be verified — see above)`. A failing silent token refresh uses the same callback with the message prefixed `Token refresh failed (will retry): ` (`Token refresh failed: ` after an auth close code), so it never reads like the connect failure.

#### Configuration

These config fields control tunnel behavior:

- `http_enabled: bool = True` — when `False`, uvicorn doesn't start. Only tunnel transport is available. Toggle via the settings dialog checkbox.
- `tunnel_server_url: str` — WebSocket URL of the tunnel relay server. Default is `wss://tunnel.ankimcp.ai` (production). Point at `ws://localhost:3004` for local relay development. Validated as a `ws://` or `wss://` URL (host required, no credentials/query/fragment). An invalid value never blocks startup or HTTP: the tunnel is reported unavailable with the reason in the settings dialog (Connect disabled), the tunnel log (on a connect attempt), "Copy diagnostics" and a startup warning (console, `ankimcp.log`, dialog). Nothing is auto-corrected — `https://` is not rewritten to `wss://`.
- `tunnel_client_id: str` — OAuth client identifier. Default is `ankimcp-cli` (shared with the TypeScript CLI).
- `tunnel_proxy: str = "auto"` — one setting for BOTH the tunnel WebSocket and the login/refresh HTTP calls. `"auto"` follows the system/environment proxy but only ever uses an HTTP-type one (`http://`/`https://`, via CONNECT; keys `https` then `all` for a secure target, `http` then `all` for a plain one; the OS bypass list is checked first with both `host` and `host:port`). `"none"` is always direct. An `http(s)://` URL is used exactly (`user:password@` becomes Basic proxy auth). SOCKS is never supported (python-socks is not vendored): a `socks*://` value is rejected like any invalid value, and a system whose only proxy for the target is SOCKS (or an unusable/malformed entry) is a TERMINAL `TunnelProxyError` — `ProxyUnusableError` for login/refresh (an `AuthError` subclass whose `error_code` is `proxy_unsupported`; callers branch on the class, never on `error_code`, which shares a namespace with server OAuth codes), and for the tunnel a stop `on_stopped(protocol.PROXY_UNUSABLE_STOP_CODE, <full actionable message>)` with no `on_error` call — a channel a relay cannot produce, so a server-sent error code `proxy_unsupported` is just a server error. `ConnectionManager` shows that stop as one `Proxy error: <message>` panel line, `reconnect.py` writes the single log record; no backoff and no silent direct fallback. Invalid values follow the `tunnel_server_url` pattern (startup warning + `tunnel_config_error`). Routes are resolved per attempt / per request, never cached, and reported as one masked `Route:` line (`on_route`). `ConnectionManager.tunnel_proxy_setting` is the single parsed setting handed to the auth client, the reconnect manager and the login dialog. Credentials never reach logs, the panel or exception text: `client.py`/`auth.py` mask library error text, and `file_log._RedactingFilter` has its own `scheme://user:password@` pattern (it must not import from `tunnel/`).
- `show_toolbar_indicator: bool = True` — when `True`, adds the persistent `● AnkiMCP` status dot to Anki's top toolbar (see `ui/toolbar_indicator.py`). Set `False` to hide it.

There is no `mode` field. HTTP is always-on by default (controlled by `http_enabled`). Tunnel never auto-connects — the user must explicitly click "Connect Tunnel" in the settings dialog each time.

#### Credential Storage

Credentials are addon-owned: stored in the addon's `user_files/credentials.json` (preserved across addon updates) with `0o600` file permissions, in a directory created at mode `0o700`. They are **not** shared with the TypeScript CLI — the CLI keeps its own credentials under `~/.ankimcp/`, so the addon and CLI authenticate independently. The on-disk format is identical to the CLI's `CredentialsService`, but there is no migration or read-fallback: a user who previously logged in via the CLI (or an older addon build that used `~/.ankimcp/`) must log in again from the addon. The `Credentials` dataclass holds `access_token`, `refresh_token`, `expires_at`, and `user` (with email and tier).

#### Settings Dialog

The settings dialog (*Tools -> AnkiMCP Server Settings...*) has:
- **HTTP section**: status display, URL, "Copy URL" button. Shows "Disabled" when `http_enabled=False`.
- **Tunnel section**: Connect/Disconnect button, status with user email + tier + URL expiry, Logout link.
- **Log section**: scrollable ring buffer of recent tunnel events (connections, requests, errors, auth).

Connect flow: check credentials -> no credentials? launch device flow login dialog -> credentials expired? silent refresh -> connect WebSocket -> show tunnel URL.

Separately, the **top-toolbar indicator** (`ui/toolbar_indicator.py`, gated by `show_toolbar_indicator`) lives outside this dialog — it sits in Anki's main `Decks | Add | Browse | Stats | Sync` strip and clicking it opens this dialog.

#### Known Issues

**SIGKILL crash**: Anki can crash with SIGKILL when the tunnel relay server restarts while a tunnel connection is active. This is under investigation. The in-memory transport redesign was partly motivated by eliminating HTTP proxying as a potential crash vector, but the issue may persist.

#### Adding Tunnel-Related Code

Follow the existing module patterns:
- Pure data/constants go in `protocol.py`
- Network I/O gets its own module (like `auth.py` for HTTP, `client.py` for WebSocket)
- UI code goes in `tunnel/ui/` and must never be imported by core tunnel modules
- Use `TunnelLog` for user-visible events (not `print()` or `logging` alone)
- All callbacks are fire-and-forget — never let callback exceptions crash the tunnel

## Adding New Primitives

### Adding a Tool

**Single-file tool:**
1. Create `primitives/essential/tools/my_tool.py` (or `gui/tools/` for UI tools)
2. Use `@Tool` decorator with name, description, required `title=`, and optional `write=True` / `destructive_hint` / `open_world_hint`
3. Rebuild: `./package.sh` — auto-discovered via `pkgutil.walk_packages`

**Tool in a group:** Add a `<domain>_<verb>_tool.py` to the domain subpackage and import it in its `__init__.py` (see "Tool Groups" above). Don't build a multi-action dispatcher — one tool per action.

**Helper files:** Prefix with `_` (e.g., `_fsrs_helpers.py`) to mark them as helpers. `walk_packages` still imports them; they just register no tool.

### Adding a Resource

1. Create `primitives/essential/resources/my_resource.py`
2. Use `@Resource` decorator with URI, description, and explicit `name`
3. Rebuild: `./package.sh` — auto-discovered via `pkgutil.walk_packages` in `__init__.py`

### Adding a Prompt

1. Create `primitives/essential/prompts/my_prompt.py`
2. Use `@Prompt` decorator with name and description
3. **Manually import** in `primitives/prompts.py` (prompts are NOT auto-discovered)
4. Rebuild: `./package.sh`

## Key Implementation Details

### Versioning & Releases

Version lives in `__init__.py:__version__`. Release process: bump version (BOTH hand-bumped literals — see below) → commit → push tag `v*.*.*` → `version-gate` job checks the tag against `__version__` (seconds, no Docker) → `test` job runs E2E → `release` job creates the GitHub Release with the `.ankiaddon` artifact → `registry` job publishes to the MCP registry. Both `test` and `release` build on the Python in `.github/build-python-version` (see "Build Python"), so the E2E suite tests the same vendored set the release ships.

There are exactly TWO versions to bump by hand, and they must be equal: `__version__` (the source of truth — it is what the tag is checked against and what the registry is published with) and the `version = "...";` literal in `flake.nix` (a consumer of that value; a stale one makes `nix build .#addon` produce a mislabelled package). `tests/unit/test_version_consistency.py` enforces the equality, and `unit-tests.yml` runs it on push to every branch, so forgetting the flake goes red immediately rather than shipping silently. It is a hand-maintained literal deliberately — deriving it in Nix was considered and rejected. Everything ELSE is derived or verified, never hand-synced. `server.json` also carries a `version`, but the schema makes it required, so it holds the sentinel `0.0.0-set-by-ci` — the `registry` job **overwrites it** from `__version__` before publishing, and NOTHING in the pipeline runs past the `version-gate` job unless the pushed tag equals `v{__version__}` — that gate is `needs`-upstream of `test`, so a mistyped tag fails in seconds instead of after a ~20-minute E2E run. `release` and `registry` still re-derive and re-check the version themselves, so re-running one job alone is verified on its own rather than trusting the gate's earlier verdict. Do not hand-sync `server.json` — it drifted to a stale `0.19.0` once and the registry silently rejected every release from 0.20.0 to 0.27.0 as a duplicate version. Version resolution + tag check live in `.github/scripts/resolve_version.py`, shared by every workflow that needs them so they cannot disagree.

**The registry result is verified, never inferred.** `mcp-publisher login` and `publish` are run, their exit codes are logged, and then **both are ignored**. The job's verdict comes from asking the registry what it actually has, via `.github/scripts/check_registry_version.py`:

`GET https://registry.modelcontextprotocol.io/v0.1/servers/{name url-encoded}/versions/{version}`

- HTTP 200 + matching `name`/`version` + `_meta["io.modelcontextprotocol.registry/official"].status == "active"` → **green**.
- HTTP 404 → **red**: the registry accepted nothing.
- Anything else (transport error, 5xx, 429, unparseable body) → **red**: could not verify, re-run the job.

The `%2F` encoding of the `/` in the server name is mandatory (an unencoded slash 404s), and the exact-version endpoint is used deliberately instead of `?search=`, which is nginx-cached with a 30s TTL and no purge-on-publish and would additionally paginate out of correctness over time.

Do NOT reintroduce error-text classification. Three successive attempts to grade the release by pattern-matching the publisher's output all failed open; the last one because the registry's DNS-auth 401 body embeds the Go resolver's `lookup <domain> on 34.118.224.10:53: no such host`, which any "is this a transport failure?" allowlist reads as an outage. The strings belong to someone else and can be reworded at any time. This design also makes the job idempotent: on a re-run after a successful publish the publisher fails with a duplicate-version error, that is ignored, and verification finds the version live and passes.

**Job split.** `release` (builds + publishes the GitHub Release, `contents: write`) and `registry` (`needs: release`, `contents: read`) are separate jobs so a registry problem can be re-run alone. That matters because `package.sh` does a fresh `pip download` on every build with only `mcp` and `typing-extensions` upper-bounded, so a rebuild of the same tag is not byte-identical — re-running the `release` job would otherwise replace an `.ankiaddon` users may already have downloaded. Two guards: the `registry` job cannot touch the Release (read-only token), and `Create Release` sets `overwrite_files: false` so even an accidental "Re-run all jobs" leaves the published asset alone.

**Drift check.** `.github/workflows/registry-drift.yml` runs weekly (and on demand), reads `__version__` off the default branch and does the same exact-endpoint GET. On anything but a clean yes it opens a `registry-drift`-labelled issue — deduped to at most one open issue at a time — and fails the job. This exists because nothing ever compared registry state to repo state, and that gap is what cost two months.

### Source Install Mode (Nix)

When installed from source (Nix, pip), vendored packages aren't used. `__init__.py` sets `_USING_SYSTEM_PACKAGES = True` and skips vendor path setup + conflict detection. The flag is toggled by checking whether system packages are importable before prepending the vendor path.

### No Linter / Formatter

This project has no pyproject.toml, ruff, flake8, or any configured linter. Don't try to run lint commands — they won't work.

### Profile Lifecycle

- Server starts on `profile_did_open` hook (HTTP auto-starts if `http_enabled`, tunnel never auto-starts)
- Server stops on `profile_will_close` hook (both HTTP and active tunnel)
- Fallback cleanup on `app_will_close`

### pydantic_core / rpds Runtime Loading

`pydantic_core` is lazy-loaded from PyPI at runtime via `dependency_loader.py` because it contains platform-specific binaries that can't be bundled in a single addon file.

`rpds` (from `rpds-py`) is a second native dependency handled by the same loader (`_ensure_rpds_with_callbacks`, wired in `__init__.py`), but it is almost never downloaded: Anki ships `rpds` transitively via its own `jsonschema`, so the common path is a plain `import rpds` with no network access. Both are cached under a resolved cache root (`dependency_loader._resolve_cache_root()`) — see "Native Dependency Cache Location" below for where that is, and "Background-thread / dependency-load resilience" below for the hardened load/retry/atomic-swap behavior shared by both.

### Native Dependency Cache Location

The pydantic_core/rpds cache does NOT always live inside the addon's own folder. Verified on a real Windows 11 VM:

- A loaded native extension (`.pyd`) can be **renamed/moved** on the same volume while the process holds it open, but it **cannot be deleted**.
- Anki updates and uninstalls an addon by **deleting its whole folder** (`aqt/addons.py` `_install` / `AddonsDialog.onDelete`). If the cache — and its locked `.pyd` — lives inside that folder, the delete dies halfway through and guts the addon (hundreds of files gone, `vendor/` emptied).

So the cache root is resolved per ensure-call by `dependency_loader._resolve_cache_root()`:
- **Preferred**: `<mw.pm.base>/ankimcp/<addon_folder_name>/cache` — outside the addon folder entirely, keyed by the installed folder name (`124672614` on AnkiWeb, `anki_mcp_server` from source) for the same one-cache-per-installed-copy isolation the old in-folder cache gave for free.
- **Fallback**: the legacy in-folder `CACHE_DIR` (`anki_mcp_server/_cache/`), used when `mw`/`mw.pm.base` isn't available or the preferred directory can't be created/written to.

`_resolve_cache_root()` only **decides** a root — it has no destructive side effects, and never touches the legacy `_cache/` dir itself. The legacy in-folder cache is removed only by `dependency_loader._cleanup_legacy_cache_dir_if_out_of_folder()`, called from `_ensure_pydantic_core_with_callbacks` / `_ensure_rpds_with_callbacks` **after a SUCCESSFUL outcome only** — i.e. only once the dependency has actually loaded (import or download) from the preferred out-of-folder root. A failed download to the preferred root (e.g. offline) therefore leaves the legacy cache exactly as it was, so it's still available as a working fallback on the next attempt; deleting it eagerly (the pre-fix behavior) could leave a user with no usable cache at all. On top of that, cleanup is a no-op whenever the legacy `CACHE_DIR` (or any path nested under it) is present on `sys.path` in this process — meaning a native extension may already be loaded from it — since deleting around a locked `.pyd`/`.so` in that case would recreate the exact gutting bug this relocation exists to avoid.

Since the cache is no longer guaranteed to be deleted along with the addon folder, `native_cache_cleanup.py` registers TWO hooks to clean it up / get it out of the way explicitly:

- `on_addons_dialog_will_delete_addons` on `gui_hooks.addons_dialog_will_delete_addons` — fires **only for deletion triggered from the Add-ons dialog** (uninstall). It is **cleanup-only** and never touches the download/retry logic:
  - POSIX: deletes the cache directories outright.
  - Windows: **renames** each into the temp dir (`os.rename`, unique `ankimcp-cache-<addon_folder_name>-<unix_ts>` name) instead of deleting, since the `.pyd` may still be loaded. Deliberately never `shutil.move` — its cross-volume fallback is copy-then-delete, which can copy the open `.pyd` successfully and then fail to delete the source, leaving BOTH behind instead of one. A failed `os.rename` (e.g. WinError 17, temp dir on another volume) is swallowed and the target is left in place.
- `on_addon_manager_will_install_addon` on `gui_hooks.addon_manager_will_install_addon` — closes the update-path gap: Anki's own update path (`download_addons` → `install` → `_install` → `backupUserFiles` → `deleteAddon`) never fires `addons_dialog_will_delete_addons`, so an install with a legacy in-folder cache still present was still exposed to the original Windows update failure. This hook fires right before `_install`, only acts when `module` is our own add-on folder name, and does two things in order: (1) on Windows only, relocates the **legacy** in-folder cache (`relocate_legacy_cache_before_update`, which reuses the exact same `_remove_or_relocate` primitive the delete hook uses) **whenever that directory exists** — there is no "fallback mode" gate, presence of the directory is the only signal checked; (2) releases the file-log handle via `file_log.release_log_handle` (see "Diagnostic File Logging" below) so it can't block `backupUserFiles`'s rename of `user_files`. Relocation runs FIRST and log release LAST, deliberately, so the handler's own INFO/WARNING lines about the relocation still land in the file before the handle closes. It NEVER touches the out-of-folder cache — that lives outside the folder being replaced and survives updates untouched. For AnkiWeb updates this hook runs on Anki's **background thread** (`taskman.run_in_background`), so it stays Qt/UI-free. Relocation deliberately does NOT apply the `_legacy_cache_in_use()` guard that gates `dependency_loader._cleanup_legacy_cache_dir`'s *deletion* of the legacy cache: that guard exists to avoid deleting around a loaded `.pyd`/`.so` (a delete of an open native extension fails outright on Windows), but this path *renames* the cache, which Windows permits even while the extension is loaded — renaming a possibly-loaded cache before Anki's own delete is the whole point of this hook.

Both hooks are wrapped so no exception can escape them: Anki drops a hook callback that raises (and never re-invokes it), so a raise here would look like nothing happened; on `addon_manager_will_install_addon` specifically, a re-raise aborts Anki's **whole batch update of every add-on**, not just ours. The registration itself lives in `__init__.py` **before** the `ensure_pydantic_core()` / `ensure_rpds()` gates on purpose: a gutted add-on (native extension deleted/moved mid-update on Windows) aborts import at one of those gates, and the hooks need to already exist at that point so the user's next uninstall/reinstall from the Add-ons dialog can still clean up the orphaned out-of-folder cache.

**Known residual gotcha**: the update TO the first version carrying the install-hook fix still fails once on Windows, because the OLD (already-loaded) code doesn't have the hook yet to release its own lock. Verified workaround: disable the addon → restart Anki → Check for Updates → re-enable → restart again. Every update after that first one is covered by the hook.

`dependency_loader._get_mw()` reads `sys.modules["aqt"]` instead of importing `aqt` — this keeps the standalone-module path (`spec_from_file_location`, e.g. the `anki-compat.yml` CI smoke script and the unit-test loaders) from dragging PyQt6 into a process that never otherwise touched Qt. Inside real Anki, `aqt` is always already imported before add-ons load, so behaviour there is unchanged.

### DNS Rebinding Protection

ENABLED on the HTTP transport with a loopback Host/Origin allowlist, built in `transport_security_config.build_transport_security(config)` and passed to `FastMCP` in `mcp_server.py`. The defaults (`DEFAULT_ALLOWED_HOSTS` / `DEFAULT_ALLOWED_ORIGINS`) mirror the MCP SDK loopback auto-default so ordinary localhost clients keep working. To expose the HTTP server through a tunnel/reverse proxy (Cloudflare, ngrok), operators ADD their hostname/origin to the `http_allowed_hosts` / `http_allowed_origins` config fields (which are appended to the defaults) — NOT by disabling protection. The tunnel (WebSocket) transport bypasses HTTP middleware entirely and is unaffected by this policy.

### CORS Configuration

Configured via addon settings (`cors_origins`, `cors_expose_headers`). Empty `cors_origins` = CORS disabled. The `mcp-session-id` and `mcp-protocol-version` headers must be exposed for browser-based MCP clients (Streamable HTTP protocol requirement). See `config.py` for the full `Config` dataclass. CORS only applies to the HTTP transport — the tunnel path bypasses HTTP entirely.

### API Key (Optional HTTP Auth)

`Config.http_api_key` (default `""`) adds an OPTIONAL shared-secret auth layer on the HTTP transport, gated by a non-empty value. Implemented in `http_auth.py`: the pure `is_authorized` helper (constant-time `hmac.compare_digest`, Bearer scheme) plus `ApiKeyAuthMiddleware`, a RAW ASGI middleware — NOT `BaseHTTPMiddleware`, which would buffer the full response and break SSE (`text/event-stream`) streaming. Wired in `mcp_server.py` `_run_http_mode`, applied to the MCP app FIRST so CORS ends up OUTERMOST (CORS → Auth → MCP); empty key = middleware not applied. ALL http methods (including `OPTIONS`) require the key — genuine CORS preflight is short-circuited by the outer CORS layer and never reaches auth. On failure it returns `403` with NO `WWW-Authenticate` header (never `401`, which would trigger MCP OAuth 2.1 discovery and fail confusingly). HTTP-only: it does not touch the tunnel / in-memory transport path, which has its own OAuth. `validate_http_api_key` (advisory, never rejects) warns on a whitespace-bearing key (never authenticates) or a short/weak key, wired into the startup-validation site in `__init__.py` alongside `validate_http_allowlist`.

### HTTP Path Prefix (Secret Path)

`Config.http_path` (default `""`) lets the operator move the MCP endpoint off `/` to an obscure prefix like `"my-secret"` → served at `/my-secret/`. Used for security-through-obscurity when exposing the server through a tunnel. Normalization happens in `mcp_server.py` (`streamable_path = f"/{http_path.strip('/')}/"`). Tests live in `tests/e2e/test_secret_path.py`.

### Diagnostic File Logging (`file_log.py`)

`Config.log_to_file` (default `False`, opt-in) enables a rotating log at `user_files/ankimcp.log` (`RotatingFileHandler`, ~1MB x 3 backups). `file_log.py` is **STDLIB-ONLY** by design — it must survive failures in the vendored layer (pydantic/mcp/...), so it must never import a vendored/third-party package. It is initialized in `__init__.py` **before** vendor-path setup and `ensure_pydantic_core()`, reading the flag via `_read_log_to_file_flag()` (stdlib-only: tries `mw.addonManager.getConfig`, falls back to reading `config.json` + `meta.json` off disk).

Key pieces:
- **Redaction**: `_RedactingFilter` masks the `http_api_key`, OAuth tokens, any `Bearer <token>`, and the `user:password@` part of any `scheme://` URL (proxy credentials) before a record hits disk. Exact secrets are registered at runtime via `register_secret()` (api key in `_on_profile_opened`, tokens in `CredentialsManager.load/save`); `Bearer` tokens and URL userinfo are masked structurally by regex (the URL pattern is duplicated from `tunnel/proxy.py`, and a unit test pins the two together). Never let a secret reach the file.
- **Diagnostics snapshot**: `build_diagnostics_snapshot()` is the SINGLE source of truth for the startup-log block AND the "Copy diagnostics" settings button. It reports addon/Anki/Qt/Python versions and, for each shared lib (pydantic, pydantic_core, typing_extensions, mcp, starlette, uvicorn, google.protobuf, certifi, urllib3), inspects `sys.modules` WITHOUT force-importing — reporting `__version__`/`__file__` of the already-loaded copy (provenance for cross-add-on conflict diagnosis). Logged twice: pristine at `startup`, again `post-dependency-load`. Every field is gathered defensively. A closing **TLS block** reports `SSL_CERT_FILE` / `SSL_CERT_DIR` / `SSLKEYLOGFILE` (each prints "not set", "(empty)", or the path classified: missing / directory / not a regular file / file for the two file vars, plus `, cannot open: ...` for the probed `SSL_CERT_FILE`; missing / not a directory / directory for `SSL_CERT_DIR`, as for the verify capath), the class currently bound to `ssl.SSLContext` (reveals truststore injection), `ssl.OPENSSL_VERSION`, `ssl.get_default_verify_paths()`, and certifi's `where()` bundle. `SSL_CERT_FILE`, the certifi bundle (only if certifi is already in `sys.modules` — never force-imported) and the active verify cafile are probed with a read-only open-and-close after an `isfile` guard (a FIFO/device is never opened), so a Windows Deny-Read ACL or share lock shows up as `file, cannot open: <Type>: <error>`; `os.access` is not used because on Windows it ignores ACLs and share modes. `SSLKEYLOGFILE` is never opened (it is an append-mode key log) and `SSL_CERT_DIR` / the verify capath are only stat'ed. `ssl` is imported lazily inside the helpers so a broken `ssl` can't take the module down.
- **Logger naming**: the handler attaches to the addon's top-level logger (`__name__.split(".")[0]`), so every `logging.getLogger(__name__)` in the addon propagates into the file. The same handler instance is additionally attached to the explicit `_FORWARDED_LOGGER_NAMES` list — `mcp.server.transport_security` (the vendored SDK's DNS-rebinding-protection Host/Origin rejections) and `uvicorn.error` (bind failures such as port already in use, and "Exception in ASGI application" tracebacks) — so those records reach the file even though neither logger propagates into ours. The `uvicorn.error` entry only works because `mcp_server.py` passes `log_config=None` to `uvicorn.Config`: uvicorn's default log config runs `dictConfig`, which strips any handler already attached to that logger (see "Never let anything call `logging.config.dictConfig`" under Known Gotchas). The root logger is still untouched (no unrelated Anki logging captured).

The settings dialog embeds `DiagnosticsSection` (a QWidget like `TunnelSettingsSection`) with "Open log folder" (`QDesktopServices.openUrl`) and "Copy diagnostics" buttons. UI stays out of `file_log.py`; the snapshot builder lives in the stdlib-only module and is called from both startup and the button.

**Releasing the handle**: `file_log.release_log_handle(reason)` logs `reason` then tears the handler down (`init_file_logging(enabled=False, ...)` — idempotent, never raises). Two call sites use it: (1) `__init__.py`'s dependency-gate abort branches (`ensure_pydantic_core()` / `ensure_rpds()` failing, and the vendor-package-missing branch in `_setup_vendor_path()`) call it right before raising `ImportError`, so the abort reason still reaches the file but the handle is closed before the add-on gives up; (2) `native_cache_cleanup.on_addon_manager_will_install_addon` calls it before Anki's own install/update path runs `backupUserFiles` (an `os.rename` of `user_files`), because an open `ankimcp.log` blocks that rename on Windows and fails every update retry until the user deletes the folder by hand. Both call sites treat a failure in the release itself as non-fatal — it's wrapped so it can never mask the original failure it's cleaning up after.

The teardown branch (`init_file_logging(enabled=False, ...)`) makes the handler inert — `setLevel(logging.CRITICAL + 1)` — **before** `removeHandler`/`close()`, not after. This runs on a background thread while other code may still be logging: `Logger.callHandlers` can already hold a reference to the handler between our `removeHandler()` and `close()` calls, and `FileHandler.emit()` **re-opens** its file whenever `self.stream is None` (our mode is `'a'`, not `'w'`) — exactly the state `close()` leaves it in. Raising the level first makes `callHandlers`' `record.levelno >= hdlr.level` check reject the record before `emit()` can run, closing that race before it can silently recreate the very file handle being released.

**A deliberate trade-off**: once `on_addon_manager_will_install_addon` releases the handle, file logging stays OFF for the rest of that Anki session — nothing re-attaches it, even if the update then fails for an unrelated reason. Restarting Anki is what re-initializes it. This is intentional: re-attaching mid-session would reopen exactly the handle this hook exists to release, and the failure mode being guarded against (a blocked `os.rename` on Windows) is worse than a temporarily quiet log.

### Background-thread / dependency-load resilience

- The MCP server's background daemon thread target (`mcp_server.py` `_run`) wraps `asyncio.run(_async_main())` in a `try/except BaseException` that logs the full traceback (`exc_info=True`). Without it, any exception — setup phase (building FastMCP, registering tools) or serve phase (uvicorn) — would silently kill the thread, leaving a client to hang. Mirrors the existing `_run_tunnel` guard. It also records the failure as `McpServer.fatal_error`, which the settings dialog and diagnostics snapshot show, and `connect_tunnel()` refuses with an error line in the tunnel log panel when the loop is dead. Bind failures (`OSError`, or `UnicodeError` for an unencodable host) and failures inside uvicorn's own startup never reach this guard — `_run_http_mode` handles them (see "Port Already in Use"). Everything else in `_run_http_mode` still does: an exception from `streamable_http_app()`, `uvicorn.Config(...)`, middleware construction, or anything after uvicorn reports `started`.
- `dependency_loader.py` hardens the cached-`pydantic_core`/`rpds` load: a **pre-flight `open()`** of the native `.pyd`/`.so` surfaces lock/permission problems as an `OSError` with a real `winerror`/`errno` (a bare `import` masks them as an errno-less `ImportError`). `_classify_native_load_error` maps WinError 32 → locked (transient), 5 → access-denied, ENOENT → missing. `_import_with_lock_retry` retries ONLY the lock class with short exponential backoff (~50/100/200/400ms), never access-denied or missing. Re-downloads use an **atomic temp-swap** (`_atomic_swap_dir`): extract into a fresh sibling `.tmp-*` dir, write markers there, then `os.replace`-swap into the cache (moving any existing dir aside first, restoring it if the swap fails). A failed re-download therefore NEVER destroys an existing good cache.
- **Download timeout + bounded retry + overall budget** (issue #73): the PyPI metadata request and the wheel fetch each get a `_NETWORK_TIMEOUT_SECONDS` (30s) `urlopen` timeout — but that bounds only a SINGLE socket operation, not the whole download: a server trickling one byte every 29s never trips it. On top of the per-socket timeout there are two more layers:
  - Up to `_DOWNLOAD_MAX_ATTEMPTS` (3) attempts per request with a sliced, UI-pumping, cancellable backoff (`_wait_with_ui_pump`, polling every `_BACKOFF_POLL_INTERVAL_SECONDS` = 0.05s) between them, via the shared `_retry_network_call` helper. The backoff is sliced (not a single blocking `time.sleep`) because a plain sleep freezes Qt: `QProgressDialog.wasCanceled()` only reflects a click once an event-loop pump delivers it, so a single long sleep makes Cancel unresponsive for the whole backoff.
  - A single overall wall-clock budget, `_DOWNLOAD_TOTAL_BUDGET_SECONDS` (180s), covering the ENTIRE network phase (metadata fetch + all its retries + wheel fetch + all its retries), captured once at the start as a deadline and checked after every `read1()` call, before every retry attempt, and inside the sliced backoff wait. Both fetches read via `response.read1(_DOWNLOAD_CHUNK_SIZE)`, not `response.read(n)`: `read(n)` LOOPS on the socket until it has the full `n` bytes or EOF — a server trickling one byte every 29s would let a single `read(65536)` call block for the entire download, and the budget check between calls would never run. Each underlying socket operation inside a `read1()` call is bounded by the 30s socket timeout, but "at most one such operation per call" is exact only for a NON-CHUNKED response — a CHUNKED response's `read1()` can cost a small constant number of additional socket reads (trailing CRLF, next chunk-size line, data), each independently bounded the same way. Exceeding the budget raises `_DownloadBudgetExceeded` — a dedicated exception, deliberately NOT a `TimeoutError`, so the retry classifier never retries it. It is TERMINAL: same cleanup as any other failure, plus a clear user-facing message ("download timed out after N seconds...").

    Concretely: a dead connection that never accepts a socket read fails fast, in roughly `3 × 30s + 1s + 2s` ≈ 93s (three timed-out attempts plus the two backoff waits between them) before the error dialog appears — well under the 180s budget. Worst case is the budget plus one in-flight `read1()` call for a plain response — roughly `180s + 30s` ≈ 210s — and up to roughly `180s + 90s` ≈ 270s for a chunked response, whose `read1()` can span more than one bounded socket read.

    A truncated body — a server that advertises a `Content-Length` and then closes early — is caught explicitly: both fetches compare the received byte count against the header (when present) and raise `urllib.error.ContentTooShortError` on any mismatch, short or long. It's a `URLError` subclass, so it's retried like any other network-class failure, restoring the detection `urllib.request.urlretrieve` used to provide (`if size >= 0 and read < size: raise ContentTooShortError`) before it was replaced by the chunked read above. Without it, `read1()` returning `b""` on an early close looks identical to a clean EOF, and the truncated wheel would only be caught later by `zipfile` as a non-network-class `BadZipFile` that is never retried. The check is skipped when the response is chunked (`response.chunked`): `http.client` ignores `Content-Length` for a chunked body's framing, so a non-conformant server sending both headers must not have the irrelevant header used to reject a good body — the header is still used for the progress percentage, which is clamped.

  The wheel fetch itself is a chunked `urlopen` read (`_fetch_wheel_bytes`, `_DOWNLOAD_CHUNK_SIZE` = 64KB) rather than `urllib.request.urlretrieve`, which has no timeout at all. `yield_ui()` fires on every chunk unconditionally (not just when `Content-Length` is known), so Cancel stays responsive even against a server that never sends that header.

  Retries are strictly network-class-only (`_is_retryable_network_error`): timeouts (`TimeoutError`, which `socket.timeout` has aliased since Python 3.10), `ConnectionError` (reset/aborted), HTTP 5xx, `ssl.SSLError` (raised mid-read, a plain `OSError` subclass — not caught by the `ConnectionError`/`URLError` checks), and `http.client.IncompleteRead` (server closed before delivering the promised bytes). NEVER retried: a user cancel, an HTTP 4xx, a version mismatch, a wheel-selection failure, `_DownloadBudgetExceeded`, and — deliberately — generic `OSError` (a full disk during the write must fail fast, not retry). A partial wheel file from a failed/cancelled/budget-exceeded attempt is discarded, never reused on the next attempt.

### Transports (No Mode Enum)

There is no `Config.mode` field and no `is_valid_for_mode()` — the addon does not model connectivity as a single selectable "mode." Instead it has two **independent** transports that can each be on or off at the same time:

- **HTTP** — gated by `http_enabled` (default `True`). When enabled, uvicorn serves the Streamable HTTP endpoint.
- **Tunnel** — never auto-started. The user explicitly clicks "Connect Tunnel" in the settings dialog; configured via `tunnel_server_url` / `tunnel_client_id` / `tunnel_proxy`.

Both share one `Server` object and run on the same asyncio loop (see "Tunnel Architecture"). Don't add `mode`-based conditionals — branch on `http_enabled` and the tunnel's connection state instead. HTTP failing to start does not end the loop, so the tunnel stays usable. `ConnectionManager.http_running` is the truthful HTTP state (enabled AND `McpServer.loop_alive` AND `McpServer.http_started`), and `ConnectionManager.http_error` gives the reason when it isn't. `ConnectionManager.loop_error` is the dead loop's `fatal_error` only (None while the loop is alive, even after a port clash) — "Copy diagnostics" uses it for the `Tunnel : unavailable (...)` line. `ConnectionManager.tunnel_config_error` is the reason the tunnel can't be used because `tunnel_server_url` or `tunnel_proxy` is invalid (None otherwise; `auth` is None then, and `connect_tunnel()` refuses with one tunnel-log error line); it also feeds the `Tunnel : unavailable (...)` line and is independent of HTTP and the loop.

### Tool Filtering

`disabled_tools` config hides tools from AI clients by exact tool name (`"sync"`, `"card_bury"`). The retired multi-action names are accepted as deprecated aliases (see "Tool Groups"); any other `"tool:action"` entry matches nothing and warns. Typos produce `print()` warnings visible in Anki's console. See `tool_decorator.py` for implementation.

**Destructive tools (opt-in)**: Tools declared with `@Tool(..., destructive=True)` are **hidden from `tools/list` by default**. The operator must opt in via the `enabled_destructive_tools` config allow-list (server-side enforcement, not just an advisory hint). Semantics:
- Exact match on the tool name, same syntax as `disabled_tools` (aliases included: `"model_fields:remove"` opts in `model_field_remove`; a bare `"model_fields"` opts in nothing).
- Composes with `disabled_tools`: destructive-not-opted-in is always hidden; `disabled_tools` applies on top (an opted-in tool can still be disabled).
- `destructive=True` requires `write=True` (`ValueError` at import time otherwise).
- Startup validation (`validate_enabled_destructive_tools`) warns on typos and on no-op entries that name a real but non-destructive tool.
- Shipped destructive primitives: `change_note_type` and `model_field_remove`. Both stay hidden until named in `enabled_destructive_tools`.

**Opt-in tools**: Tools declared with `@Tool(..., opt_in=True)` are **hidden from `tools/list` by default**, the same mechanism as `destructive` but for tools that are opt-in for reasons other than being dangerous (new/experimental surface area). The operator opts in via the `enabled_opt_in_tools` config allow-list, exact-name match, composing with `disabled_tools` and independent of the destructive gate. Unlike `destructive`, `opt_in=True` does NOT require `write=True`. Startup validation (`validate_enabled_opt_in_tools`) mirrors `validate_enabled_destructive_tools`. Shipped opt-in primitives: `gui_deck_review` and `gui_answer_card` (the GUI hands-free review-session tools), both stay hidden until named in `enabled_opt_in_tools`.

### Pending Full-Sync Flag (`schema_state.py`)

Every model-mutating tool's success payload carries `will_force_full_sync` (`RESULT_KEY`), added by `attach_full_sync_flag(result, col)`. Contract:

- It reports the **actual post-write collection state** (`Collection.schema_changed()`, i.e. `scm > ls`), never a hardcoded per-tool guess.
- The flag is **collection-wide and sticky**: once anything marks the schema modified it stays `True` until a full sync clears it. So a tool that changed nothing schema-wise can still legitimately report `True`, and no tool may claim `False` on its own authority.
- Reads are **fail-safe**: an unexpected failure logs and resolves to `True` (an unnecessary precautionary sync beats an overwritten device).
- Attach at **one site per tool — the dispatch point** — so a new success path can't silently omit the key.
- Which operations dirty the schema: field ordinal changes (`model_field_add` / `_remove` / `_reposition`), `change_note_type`. A pure **`rename` does NOT** — rslib's `schemachange.rs` only calls `set_schema_modified` when ordinals move. Adding a new notetype doesn't either.
- `FULL_SYNC_FLAG_DOC` is the single shared description snippet; append it rather than paraphrasing the caveat per tool.

### Patch Mode (`_patch_helpers.py`)

`update_model_styling`, `update_model_templates` and `update_note_fields` each accept an alternative `old_str`/`new_str` input mode alongside their full-content parameters. The shared contract lives in `_patch_helpers.py`:

- `old_str` must match **exactly once** (`str.count`, non-overlapping). Zero matches = stale client view, more than one = ambiguous; both raise `HandlerError` and write nothing.
- The zero-match error embeds a short excerpt of the current content anchored near the closest partial match, so the caller can re-sync without an extra read call.
- `select_mode` enforces that full-content and patch params are mutually exclusive (presence-based, so `{}` selects full mode and is rejected by `reject_empty_full_input`); `require_patch_pair` rejects a half-specified patch.
- **JSON-literal caveat** (`JSON_LITERAL_CAVEAT`): FastMCP pre-parses string args whose annotation isn't exactly `str`. Our patch params are `str | None`, so a value that is entirely valid JSON (`null`, or a whole array/object) is `json.loads`'d in transit — `null` arrives as `None`, a list/dict fails validation. The vendored SDK isn't ours to patch, so the tool descriptions tell callers to include an adjacent context character.

### Deck Names (`_deck_name_helpers.py`)

The two tools that create normal decks (`create_deck`, `card_change_deck`) call `resolve_deck_target(col, name)` in their tool file before calling Anki. It always rejects an ASCII control character (U+0000–U+001F, U+007F — Anki strips them from each level, so `A:\x01:B` would be stored as the one-level deck `A::B`), a blank name and any empty/whitespace-only level. The `MAX_DECK_DEPTH` (10) limit applies only when the deck doesn't exist yet (`col.decks.id_for_name`, the case-insensitive lookup `decks.id()` reuses): an existing deck of any depth is accepted. Anki itself would turn an empty level into a deck named `blank` and only refuses once 11+ missing ancestors would be created (`rslib/src/decks/addupdate.rs`, `first_existing_parent`), with a bare backend error. `MAX_DEPTH_DOC` is the shared description snippet. `filtered_deck_upsert` also creates decks (and missing parents) but does not use the helper yet.

### Note Type, Field and Template Names (`_notetype_name_helpers.py`)

Anki silently rewrites names when it saves a note type (`rslib/src/notetype/mod.rs` `prepare_for_update`): field names lose every `:` `{` `}` `"` and a leading run of `#` `/` `^` (`NoteField::fix_name`), template and note type names lose `"`, everything is normalized to NFC, and a case-insensitive duplicate (Anki's unicase, mirrored with `str.casefold()`) gets `+` appended instead of an error. `str.casefold()` (Unicode 15.1) also equates a few pairs added in Unicode 13+ (e.g. U+A7C7/U+A7C8) that unicase 2.6.0 keeps apart, so those are refused although Anki would store both: the safe direction. `create_model`, `model_field_add` and `model_field_rename` therefore validate every name with this pure helper **before any write** and refuse one Anki would alter, with a hint naming the offending characters or both colliding entries and, where one exists, the name Anki would have stored. Surrounding whitespace (Rust's `char::is_whitespace`, not `str.isspace()`) is trimmed and NFC applied silently: NFC is what Anki applies, but Anki trims only field names, so trimming note type and card template names (Anki stores `" T "` as is) is this add-on's own choice, for consistency. After the write each tool reports the names Anki actually stored, never its input: `create_model` reads them from the dict `mm.add()` refreshes in place (`_mutate_after_write`), the field tools re-fetch with `col.models.get(id)` because `update_dict()` does not re-read. Template content is never normalized, and template validation itself stays with Anki (`CardTypeError`). `model_field_rename` skips the field being renamed in the collision check, so a case-only rename works; renaming to the identical name is a successful no-op. Shared description snippets: `FIELD_NAME_RULES_DOC` (all three tools) and `NOTETYPE_NAME_RULES_DOC` (`create_model` only).

## Development Workflow

### E2E Tests

Most tests are E2E — the addon runs inside Anki's Qt event loop and most code touches `mw.col`, making unit testing impractical without a full Anki environment. Unit tests exist only for pure-logic modules that don't depend on Anki (e.g., `tests/unit/test_in_memory_transport.py`). The tunnel's routing is covered by `tests/unit/tunnel_proxy/`, which drives the real `TunnelClient` / `TunnelReconnectManager` / `DeviceFlowAuth` with the vendored `websockets` and `httpx` against a local TLS relay, HTTP CONNECT proxy and auth server; its test-only CA and certificate live in `tests/unit/fixtures/` (see the README there).

Tests run against a real Anki instance in Docker using [headless-anki](https://github.com/ankimcp/headless-anki). The test client is `npx @modelcontextprotocol/inspector --cli` (MCP Inspector CLI), which means **Node.js is required** in addition to Python.

```bash
# One-time setup
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

# Full cycle (build → start Docker → wait for server → test → teardown)
make e2e                        # Runs BOTH regular and filtered suites

# Or step by step:
make e2e-up                     # Build + start container (waits 5s)
make e2e-test                   # Run pytest (excludes tool filtering tests, test_gui_review_session.py and test_gui_select_card_browser_open.py)
make e2e-down                   # Stop container
```

**Two test suites**: `make e2e` runs both the regular suite (port 3141, all tools except the three gated ones: `model_field_remove`, `gui_deck_review`, `gui_answer_card` — `change_note_type` is opted in by `.docker/config.json`) and the filtered suite (port 3142, `docker-compose.filtered.yml`, which sets `disabled_tools`, `enabled_destructive_tools`, and `enabled_opt_in_tools`). `make e2e-filtered-test` runs `test_tool_filtering_e2e.py`, `test_model_fields_remove.py`, `test_gui_review_session.py` **and `test_gui_select_card_browser_open.py`** (last) — the latter three are not filtering tests themselves. `test_model_fields_remove.py` and `test_gui_review_session.py` just need the filtered container's config to see their tools at all: `test_model_fields_remove.py` needs `enabled_destructive_tools: ["model_field_remove"]`, and `test_gui_review_session.py` needs `enabled_opt_in_tools: ["gui_deck_review", "gui_answer_card"]` since those two tools are opt-in and absent from the default (port 3141) schema. The four differ in HOW they self-skip, though: `test_model_fields_remove.py` skips based on tool absence (its `_require_remove_tool` fixture checks whether `model_field_remove` is in tools/list) and so is safe to leave in `make e2e-test`'s collection without an explicit `--ignore`. `test_gui_review_session.py` instead self-skips unless pointed at port 3142 (keyed on the server URL, not tool absence, precisely so a reveal regression on port 3142 fails loudly instead of quietly skipping) -- it's still excluded via `--ignore` too, matching `test_tool_filtering_e2e.py` (which has no self-skip at all and would otherwise fail outright against the default server). `test_gui_select_card_browser_open.py` is in the filtered run for a different reason: its tests call `gui_browse`, no tool can close the Card Browser again, and `TestGuiSelectCardBrowserClosed` in `test_gui_review_tools.py` needs it closed — so the regular suite never opens it and these tests live where no browser-closed test runs (no ordering hook, so reruns against a kept container and `--ff` stay safe). It self-skips unless pointed at port 3142 (same URL-keyed check) and is `--ignore`d by `e2e-test` too.

**MCP Inspector pin**: the test client is pinned to an exact npm version, in **three literals that must stay in sync** — `INSPECTOR_DEFAULT_VERSION` in `tests/e2e/helpers.py` (used by the suite), and in the `Makefile` both `INSPECTOR_VERSION ?=` and the `override INSPECTOR_VERSION :=` empty-env fallback (used by the readiness probes). `tests/unit/test_version_consistency.py` asserts all three agree. Both files honour an `INSPECTOR_VERSION` environment variable, and `make` exports it, so `make e2e INSPECTOR_VERSION=latest` moves both at once. The pin buys reproducibility; the cost — finding upstream breakage late — is paid by `.github/workflows/e2e-inspector-latest.yml`, a nightly that reuses `e2e.yml` via `workflow_call` with `latest`. A breaking Inspector release therefore shows up as a red canary, not as a blocked release. The suite needs Inspector **2.x** specifically: a tool error must exit non-zero, write a `{"error":{"code":...}}` envelope to stderr, and still write the result envelope to stdout. It also needs `--tool-args-json` (present in the pinned 2.1.0), which `call_tool` uses for every tool call.

**Environment variables:**
- `MCP_SERVER_URL` — override server URL (default: `http://localhost:3141`)
- `E2E_MAX_WAIT` — wall-clock seconds to wait for server readiness (default: `60`)
- `E2E_KEEP_RUNNING` — set to `1` to keep container running after tests
- `INSPECTOR_VERSION` — npm version/dist-tag of the Inspector CLI (default: the pin; empty = the pin)

**Server readiness**: `conftest.py` has a `session`-scoped `wait_for_server` fixture that polls the server before any tests run — no need to manually wait. `E2E_MAX_WAIT` is a **wall-clock budget measured against `time.monotonic()`, not an attempt count**: it used to be `range(MAX_WAIT_SECONDS)`, i.e. 60 attempts, and one attempt can cost ~111s (helpers.py's 45s Inspector timeout + a silent-timeout retry + the drain), so the real ceiling was ~110 minutes. The budget bounds when polling STOPS STARTING, so the true worst case is the budget plus one in-flight probe.

**Docker setup** (`.docker/`): The `docker-compose.yml` mounts `config.json` that binds the MCP server to `0.0.0.0` inside the container (instead of the default `127.0.0.1`) so the host can reach port 3141. It also mounts a custom `entrypoint.sh` that installs the `.ankiaddon` and starts headless Anki. CI pins `ghcr.io/ankimcp/headless-anki:qt-vnc-v1.0.0` — the tag appears in FOUR files (both compose files, `e2e.yml`, `release.yml`) and `tests/unit/test_version_consistency.py` asserts they agree, so CI can't pull one image while compose runs another.

**Media URL fixture server**: both compose files also mount `.docker/media_fixture_server.py` (stdlib only), which `entrypoint.sh` starts in the background before Anki, its output going to the container's stdout/stderr (so `docker compose logs` and the CI log dumps show it, lines prefixed `media-fixture:`) (never fatal: a failed start only fails `test_media_url_download.py`, whose module fixture says so). It runs INSIDE the container, so the add-on reaches it over the container's loopback with no new image, network or pinned tag. It listens on `127.0.0.2:8765` and `127.0.0.1:8765` and serves a 1x1 PNG, same-host redirects, redirects to 127.0.0.1 and to the link-local metadata address, an oversized declared Content-Length, a 60 MB length-less stream, 404s, and per-path request counts (as the byte length of `/count/<path>`, so a test reads them by storing that URL and checking `size` — see the script's docstring). `.docker/config.json` (regular suite only) sets `"media_allowed_hosts": ["127.0.0.2"]`. Why 127.0.0.2: it is a loopback address the container can serve without any network setup, yet distinct from 127.0.0.1, which must stay blocked so `test_media_security.py::test_loopback_url_blocked` and the refused-redirect tests keep meaning something (the server's 127.0.0.1 listener turns "the blocked redirect was never followed" into a request count of 0). The filtered config has no allow-list entry; its container runs the server unused.

**Debugging failed tests:**
- `make e2e-debug` — keeps container running after start; VNC available at `localhost:5900`
- `make e2e-logs` — follow Docker container logs (`-f`; interactive only, it would hang CI)
- `make e2e-logs-dump` / `make e2e-filtered-logs-dump` — dump the last 2000 lines and exit (what CI uses)
- Run Anki from terminal to see `print()`/`logging` output:
  ```bash
  # macOS
  /Applications/Anki.app/Contents/MacOS/anki
  ```

### Writing E2E Tests

Tests use `tests/e2e/helpers.py` which wraps the MCP Inspector CLI. Available helpers:

```python
from .helpers import call_tool, list_tools, read_resource, list_resources, list_prompts, get_prompt

# Call a tool
result = call_tool("find_notes", {"query": "deck:*", "limit": "5"})

# Read a resource
info = read_resource("anki://system-info")

# Get a prompt
prompt = get_prompt("review_session", {"review_style": "quick"})
```

Test conventions:
- One test file per feature area (e.g., `test_note_tools.py`, `test_fsrs_tools.py`)
- Group related tests in classes (e.g., `class TestNoteTools`)
- Pass tool args as native Python values: `call_tool` sends the whole dict as one JSON object via the Inspector CLI's `--tool-args-json`, so every value keeps its JSON type. Don't switch back to `--tool-arg key=value`: the CLI `JSON.parse`s each such value, so a `str` param given `"0"`/`"true"`/`"null"` arrives as a number/bool/null, and an empty value is refused outright
- Check `result.get("isError") is True` for expected error responses

### Manual Testing

For changes that can't be tested via E2E (UI interactions, config dialog, tunnel):
1. Run `./package.sh`
2. Install `.ankiaddon` in Anki (double-click or *Tools → Add-ons → Install from file...*)
3. Restart Anki and check *Tools → AnkiMCP Server Settings...* for status

There are no Docker E2E tests for the tunnel path, so testing against the real relay stays manual: connect via the settings dialog and verify the tunnel URL works from an external MCP client. The connection, reconnect, login and proxy-routing logic is unit-tested in `tests/unit/tunnel_proxy/` against local servers (fixtures in `tests/unit/fixtures/`); that does not replace a real-relay check.

### No Linters or Type Checkers

This project has **no configured linters, formatters, or type checkers** (no ruff, flake8, mypy, black, etc.). Dev dependencies are just `pytest` and `pytest-asyncio`. Don't try to run linting commands or add linting configuration.

### CI / Release

- **E2E tests** run on every push and PR to `main` (`.github/workflows/e2e.yml`). Uses `concurrency: cancel-in-progress: true` — pushing again auto-cancels any in-progress E2E run for the same branch. The concurrency group includes `github.workflow`, so a nightly canary run and a push to the same ref cannot cancel each other. It also takes an `inspector_version` input on BOTH `workflow_call` (the nightly canary) and `workflow_dispatch` (re-testing one Inspector version by hand from the Actions UI) — the same input declared twice, read through the single `inputs` context, empty on push/PR.
- **Releases** trigger on `v*.*.*` tags (`.github/workflows/release.yml`): `version-gate` (tag == `v{__version__}`, seconds) → `test` → `release` (GitHub Release + `.ankiaddon`) → `registry` (MCP registry publish + outcome verification). The last two are separate jobs on purpose — see "Versioning & Releases".
- **Build Python**: every job that runs `./package.sh` (directly or via `make build`/`make e2e*`) sets up Python with `python-version-file: .github/build-python-version`, never a literal — see "Build Python".
- **Nightly Inspector canary** (`e2e-inspector-latest.yml`) reuses `e2e.yml` with `INSPECTOR_VERSION=latest`. Expected to go red occasionally; NOT a merge gate.
- **Weekly registry drift check** (`registry-drift.yml`) compares the registry against `__version__` and files a deduped issue on mismatch.
- **Anki compatibility canary** (`anki-compat.yml`) tests the import chain daily against the latest `aqt`, incl. betas. Its Linux entry also runs the three media download unit test files (including the teardown-hook guard, `TestTeardownHookGuard`) the same way the matrix below does, against the requests/urllib3 that latest `aqt` resolves from PyPI — not a launcher-pinned set, which does not exist for 26.08+. The Linux entry also runs the private Anki API canary (`test_private_anki_api.py`, see "Private Anki API"), after installing the Qt libraries `import aqt` needs; it runs on `ubuntu-24.04`, not `ubuntu-latest`, because that apt list uses 24.04's `t64` package names (as in the matrix workflow). A failure of those tests (or their setup) files an issue, as an import-chain failure does.
- **Anki version matrix** (`anki-compat-matrix.yml`, push/PR to `main`, daily, dispatch) builds the `.ankiaddon` with the build Python (`.github/build-python-version` — pip resolves markers against the build interpreter, so another Python vendors different versions) and imports it after `import aqt` under Anki 25.07.5 / 25.09.4 / 26.05, catching vendored packages that need a newer `typing_extensions` than Anki preloads (0.41.0's anyio `sentinel` crash); Anki comes from `anki-release==<ver>`, the launcher's fully pinned meta-package, because a bare `aqt==<ver>` pulls the latest `typing_extensions` and hides the bug. Each entry also runs the media download unit tests (`test_media_download.py`, `test_store_media_file_prefetch.py`, `test_tool_prefetch.py`, including the teardown-hook guard `TestTeardownHookGuard`) against that Anki's own HTTP stack — the real `anki.httpclient.HttpClient` with its pinned requests/urllib3 (25.07.5/25.09.4: requests 2.32.4, urllib3 2.5.0; 26.05: requests 2.33.1, urllib3 2.6.3). pytest is installed under a constraints file of the installed packages (a moved pin fails the job), `vendor/` comes from the built artifact, and `ANKIMCP_TEST_ANKI_HTTPCLIENT=1` makes `tests/unit/conftest.py` import `anki.httpclient` before the vendor path and makes the tests require the real client instead of falling back to their requests stand-in. Each entry then runs the private Anki API canary (`test_private_anki_api.py`, see "Private Anki API") against that Anki, even when the media tests failed; in both workflows `ANKIMCP_TEST_REQUIRE_ANKI=1` makes a missing Anki fail it instead of skipping it. The plain unit-test job (`unit-tests.yml`) has no Anki and does not set it, so the canary is skipped there; its checker tests (`test_private_anki_api_checker.py`, against a fake Anki tree) do run there.
- **Version** lives in `__init__.py` as `__version__`. Bump it there before tagging a release.
- Scheduled workflows only run from the **default branch** — new cron triggers do nothing until merged to `main`; use `workflow_dispatch` in the meantime.

## Known Gotchas

### Media Security Boundary

All media inputs (file paths, URLs, filenames) must pass through `media_validators.py` before any I/O occurs. It enforces `media_import_dir` containment (path traversal prevention) and blocks private-network URLs (SSRF prevention). Custom error subclasses of `HandlerError` (`MediaFileTypeError`, `MediaImportDirError`, etc.) carry actionable hints for the AI client, while security-relevant details (resolved paths, MIME types, resolved IPs) are logged at WARNING level for the operator's audit trail. **Never bypass these validators** when adding media-related tools.

Operator-facing config knobs (all in `config.py`):
- `media_import_dir` — restrict file-path imports to this directory (empty = no restriction)
- `media_allowed_types` — extra MIME types beyond the built-in image/audio/video set
- `media_allowed_hosts` — hosts/IPs allowed to bypass the private-network block (for `192.168.x.x` NAS-style setups)
- `media_max_download_mb` (default `50`, 1 MB = 1,048,576 bytes) — largest body a URL import may download
- `media_download_timeout_seconds` (default `20`) — total wall-clock time per URL import (DNS checks, redirects and the whole body), not per socket read. Keep it well below 25: the tunnel transport answers a tool call that takes longer than its `_RESPONSE_TIMEOUT` (25 s, `tunnel/in_memory_transport.py`) with an error, while the download may still finish and the file be stored

A non-positive or non-numeric value for either of the last two is a startup warning (`media_download.validate_media_download_limits`) and falls back to the default.

**URL downloads** (`store_media_file`'s `url` source) never run on the Qt main thread and never use urllib. The tool declares `@Tool(prefetch=download_url_source)` from `primitives/essential/tools/_media_url_prefetch.py`, which:
1. reads the add-on config through a main-thread hop (the non-tool handler `store_media_file.settings`, wrapped in `_require_col`). `mw.addonManager.getConfig` must not be called off the main thread: it re-reads `meta.json` on every call, and a read that races a main-thread write and hits a half-written file is swallowed (`aqt/addons.py` `addonMeta` returns `{}` on `JSONDecodeError`), so `getConfig` returns the shipped defaults with the user's settings dropped — `media_import_dir` and `media_allowed_hosts` would silently revert;
2. runs the same filename/source checks as the handler (`validate_store_request`);
3. calls `media_download.download_media`, which fetches with Anki's own `anki.httpclient.HttpClient` on a daemon thread of its own (never the 4-worker bridge executor or asyncio's default executor).

The handler then receives a `DownloadedMedia` in place of the URL string and only writes it; a URL string that reaches the handler is refused, never downloaded.

What `media_download.py` adds around Anki's client:
- **Validated URL == sent URL.** URL parsers disagree on the host of strings like `http://127.0.0.1\@example.com/` (stdlib: `example.com`, requests: `127.0.0.1`) or `http://faß.de/` (IDNA2003 vs IDNA2008), which once let a URL pass the SSRF check and reach another host. Each URL (initial and every redirect target) is normalised with requests' own `PreparedRequest.prepare_url`, and that prepared URL is both validated and passed to `HttpClient.get`; requests connects to `urlparse(prepared).hostname` (`requests/adapters.py` `_urllib3_request_context`), the same parse `validate_media_url` uses. URLs with whitespace/control characters, a backslash or `%` in the authority (which also covers IPv6 zone ids), a host that is not valid IDNA2008, or anything else requests cannot prepare are refused before that with `MediaUrlMalformedError` ("Malformed or ambiguous URL", code `validation_error`, hint: plain http(s) URL, IDN hosts in `xn--` form); a redirect `Location` like that, or one that cannot even be resolved against the response URL (e.g. `//[`), gives `MediaRedirectMalformedError`. A non-http(s) scheme keeps `MediaUrlSchemeError`. An internationalized host in `media_allowed_hosts` works in either spelling: the URL step (`_media_url_prefetch.allowed_hosts_as_sent`) adds, for each non-ASCII entry, the name `media_download.prepared_host` says requests sends (the same preparation as the URL's), so entries match the name the add-on connects to; an entry that cannot be prepared adds nothing.
- **Redirects.** A session `response` hook stops requests from following redirects itself; the hop loop follows them (at most 10) after checking each target, so a redirect body is never read. Cookies set by a redirect are not carried over (the old urllib code had no cookie jar either).
- **Size cap.** Content-Length over the cap is refused up front; the body is read with urllib3 `read1()` and counted (one socket read per call for a non-chunked body; for a chunked one a call can also read the chunk-size line, which is why teardown exists), so the cap also holds for chunked or length-less bodies. `Accept-Encoding: identity` is sent and a compressed response is refused, so the cap counts stored bytes and nothing is inflated.
- **Deadline.** One per URL. The asyncio side stops waiting at it and nothing is written; the worker stops itself too (per-request socket timeout `min(10s, remaining)`, deadline checked after every read).
- **Teardown and in-flight cap.** On deadline or cancellation the asyncio side shuts down every socket the download opened (pool/connection classes of that one client instance are swapped for tracking subclasses), so a worker blocked by a server trickling header or chunk-size bytes, or sending endless interim `100 Continue` responses, exits promptly. At most `MAX_CONCURRENT_DOWNLOADS` (4) workers exist at once, abandoned-but-not-exited ones included (`DownloadSlots`, owned by `download_url_source`); beyond that a download is refused with a structured error.
- **Residual risks.** Teardown cannot interrupt a DNS lookup (the validator's `getaddrinfo`, or the one inside connect) or a connect/TLS handshake in progress; those end at the OS resolver timeout or the socket timeout, holding their slot meanwhile. Connect tries every address the host resolves to in turn (urllib3 `util/connection.py` `create_connection`), each bounded by the socket timeout, so a host with N unreachable addresses can hold its slot for N socket timeouts. Teardown depends on urllib3 internals (`adapter.poolmanager`, `adapter.proxy_manager_for`, `pool_classes_by_scheme`, `ConnectionCls.connect`). If they are missing, or a swap at download start fails (a class that cannot be subclassed, an object that refuses the assignment), every swap made so far is undone and that download runs without teardown; if the swap fails for a proxy manager requests creates later, only that manager stays untracked (connections through it are not torn down, direct ones still are). Either way one WARNING per process says what happened. Without teardown, a worker abandoned in the response-header phase (or in a chunked body's chunk-size line or trailer lines) has no upper bound on its lifetime: trickled bytes, or endless `100 Continue` responses or trailer lines (http.client reads any number of them before CPython 3.13.15 and 3.14.7 and stops after 100 from those releases; Anki 25.09.5 ships 3.13.5) hold the worker and its slot until the server stops or Anki restarts (details in the `media_download.py` docstring); other untracked workers end at their socket timeout and deadline checks. `TestTeardownHookGuard` in `tests/unit/test_media_download.py` goes red when these internals change (its 100 Continue case is skipped on interpreters that already cap those responses; the header-trickle case is the guard on every interpreter). The DNS-rebinding gap documented in `validate_media_url` still applies (no IP pinning).
- **Errors.** Library error text (which can contain URLs, including proxy URLs with credentials) never reaches the client: errors carry a description, the masked detail goes to the log at WARNING.

**Using Anki's client** (deliberately not overridden):
- Requests go out with User-Agent `Anki x.y.z`; `trust_env` is on, so environment proxies and `~/.netrc` credentials apply.
- Anki 25.x: `ANKI_NOVERIFYSSL` disables certificate checks. Trust is the OS store plus certifi's bundle: anki-release 25.07.5 and 25.09.4 declare `pip-system-certs==5.2` (read from the anki-release package metadata; only 25.09.5 was inspected installed), whose `pip_system_certs.pth` runs at interpreter start and injects pip's vendored truststore (`pip._vendor.truststore`, falling back to a standalone `truststore` only if pip lacks it), so `ssl.SSLContext` and `urllib3.util.ssl_.SSLContext` are truststore's and requests' certifi `cafile` is added on top. Checked in the 25.09.5 launcher venv with normal site processing; whether the launcher itself starts Python with site processing on was not verified (with `-S` the `.pth` does not run and trust would be certifi's bundle only).
- Anki 26.x: Anki mounts `_SystemStoreHTTPAdapter` for `https://`, whose `cert_verify` sets the pool's `cert_reqs="CERT_REQUIRED"`, `ca_certs=None` and `ca_cert_dir=None` whatever `verify` says (read in the 26.9.4 `anki/httpclient.py`), so `ANKI_NOVERIFYSSL` no longer turns verification off. Whether certifi then drops out of the trust set depends on the requests version and was not exercised on a running 26.x: `ca_certs=None` only stops requests from passing certifi's file, and urllib3 loads the system default certificates only when no CA file/dir/data and no `ssl_context` are given (`urllib3/connection.py` `_ssl_wrap_socket_and_match_hostname`); requests 2.32.x passes a preloaded `ssl_context` that already has certifi's bundle loaded (`requests/adapters.py` `_preloaded_ssl_context`, 2.32.4), requests 2.34.2 has no preloaded context, and the 2.33.1 that anki-release 26.5 pins was not inspected.

**Logging policy** (detail in the `media_download.py` docstring and `_log_url`): only http(s) URLs are logged, as `scheme://host[:port]/path` with every character `str.isprintable()` rejects escaped; anything else is a placeholder naming no host. Once a URL is prepared, log lines use the prepared form, so an internationalized host appears in its `xn--` form. Library exceptions are logged by type and a description only, and no raised error keeps one (or the validator's own parse/DNS error) as cause or context. A refused redirect logs a fixed reason, never the refusal's message. Server text that reaches error messages (HTTP reason phrase, `Content-Encoding`) is cut to 80 characters and escaped; a scheme is quoted in `MediaUrlSchemeError` only when it is at most 16 characters and written as `scheme://` (in `alice:PASSWORD@host` the "scheme" is a user name), otherwise the error says "URL is not an http(s) URL".

**URL preparation** (detail in the `prepare_url` docstring): each URL is prepared three times; the second preparation is the settled form, the third must equal it, and the settled form must keep the first one's scheme and authority, otherwise the URL is refused as malformed. A prepared host with an empty label (other than one trailing dot) or a label longer than 63 characters is refused too (`getaddrinfo`'s IDNA codec would raise `UnicodeError`). The settled URL is what is validated and sent.

### Private Anki API

Private Anki API (an underscore name on an `anki`/`aqt` object, or a private `anki`/`aqt` module) is used only with the maintainer's approval. There is no list of approved names: `tests/unit/test_private_anki_api.py` finds every use in the add-on's source (`private_anki_api_scan.py`) and checks each against the installed Anki, including call signatures where inspectable (`private_anki_api_probe.py`); it runs in the Anki version matrix and the daily Anki compatibility canary.

Receivers are resolved from real type information only: imports (`from aqt import mw`), assignments (including ones made through `global`/`nonlocal`), parameter, return and property-getter annotations (a `TYPE_CHECKING` import is enough, e.g. `get_col() -> "Collection"` and `get_mw() -> "AnkiQt"` in `handler_wrappers.py`), the add-on's own classes, `typing.cast`, `type(x)`, `x.__class__` and `super()`; in Anki itself, from its annotations and `self.x = ...` assignments. Nothing is guessed from a variable's name. A receiver the scanner cannot type -- an unannotated or `Any` parameter, an unannotated helper's or property's result, a `for`/`with`/comprehension target, tuple unpacking, a builtin's or `copy.copy`-style helper's result, or a value from a stdlib module that can hold any object (`fut.result()` in a `mw.taskman.run_in_background` done-callback, `queue.Queue().get()`, `threading.local()`, `types.SimpleNamespace`, `importlib.import_module(...)`; the list is `_GENERIC_PACKAGES` in the scanner) -- fails the test with its file:line, plus the file:line of the unannotated helper, property or module-level name when the missing type is elsewhere in the add-on. A value returned by any other non-Anki library is taken to be that library's own object and is not checked, so declare every value a non-Anki library hands back before a private access on it (`col: Collection = fut.result()`). Declare its type: `x: T` (a bare declaration also covers a later `for x in ...`, `x, y = ...` or `x = ...`, because a declared type wins over the name's other bindings), `x: T = ...`, a parameter or return annotation, or `cast(T, ...)`. A union annotation (`Collection.sched: V3Scheduler | DummyScheduler`) is checked on every member, so a name that exists on only one of them fails, naming the member that lacks it; narrow it with an annotated local (`s: V3Scheduler = col.sched`). A private name an add-on subclass of Anki classes defines (override or new attribute, in its own body or in an add-on mixin it inherits) must exist on every Anki base; give the subclass's own names no leading underscore, or a `__double` (mangled) name, which is not checked. A name an add-on class inherits is checked on its external base; with several external bases, one of them Anki's (`class W(QObject, Reviewer)`), it fails as unresolved (`cast` to the base that provides it); in an add-on mixin with no external base, it is checked on the Anki base of every add-on class that mixes it in.

Forms the scanner sees: attribute access; `getattr`/`hasattr`/`setattr`/`delattr` however bound (`builtins.getattr`, `g = getattr`), `object.__getattribute__`/`__setattr__`/`__delattr__`, `o.__getattribute__`/`__setattr__`/`__delattr__`, `vars(o)[n]`, `o.__dict__[n]`, a class pattern with a private keyword (`case Reviewer(_x=v):`); a non-literal attribute name is traced to the strings it can hold only when it is a constant or the target of a plain `for` over a literal tuple/list/set; any other -- a parameter, a name read back out of a list, dict or tuple -- fails the test when the receiver may be Anki's, and is not checked when the receiver is declared as something that is not Anki's (an add-on class or Protocol, or a library class). The trade-off: a helper that takes a declared non-Anki object and a dynamic name is trusted, so passing an Anki object to it would not be checked (`media_download._AttributeSwaps.set` types `obj` as the add-on Protocol `_Swappable` for this); private `anki`/`aqt`/`_aqt` modules via `import`, and via `importlib.import_module` / `__import__` / `sys.modules[...]` with a name that traces to literals; `operator.attrgetter`/`methodcaller` with a private name always fail (their target is invisible). Not supported, so do not use them on Anki objects: `inspect.getattr_static`, `functools.partial(getattr, ...)`, `vars(o).get(...)` and other dict methods on `vars()`/`__dict__`/`sys.modules`, `importlib`/`__import__`/`sys.modules` with a name that does not trace to literals, `exec`/`eval`, a function assigned onto an Anki class (`Reviewer.f = Own.f`: inside it `self` is typed as `Own`), and a decorator that changes what a function returns (the return annotation is trusted). What is reached through a private object is checked as private API only in one expression (`col._backend.grade_now(...)`); after `b = col._backend`, `b.grade_now(...)` is not checked.

Feature detection is a hard requirement: `getattr(obj, "_x", None)`, `hasattr(obj, "_x")` and `obj._x` inside `try/except AttributeError` are checked like any other access, so a private member that exists only in some supported Anki versions keeps the older matrix entries red. That is deliberate: such a use needs the maintainer's decision.

### Cloze answers in rendered questions

`card.question()` / `card.render_output().question_text` embed the cloze deletion's answer verbatim in a `data-cloze="..."` attribute on the `<span class="cloze">` — rendering alone does not hide it from an AI client. Every tool that hands a question to an AI client must render through `primitives/essential/tools/_render_helpers.py`, which strips that attribute. Never call `card.question()` directly in a tool.

### Never let anything call `logging.config.dictConfig`

The add-on shares one `logging` module with Anki and every other add-on. A non-incremental `logging.config.dictConfig()` or `fileConfig()` first runs `logging.shutdown()` over every handler in the process, which (with the default `logging.raiseExceptions = True`) swallows only `OSError`/`ValueError` — anything else one foreign handler raises kills our MCP background thread, tunnel event loop included (seen in the wild as `RuntimeError: cannot release un-acquired lock`). uvicorn does this through its default `log_config`, so `uvicorn.Config` in `mcp_server.py` must keep `log_config=None`. `log_level` still sets the `uvicorn.error` / `uvicorn.access` / `uvicorn.asgi` levels, uvicorn's records propagate to the root logger (Anki's stdout handler) instead of uvicorn's own stderr/stdout handlers, and with `log_to_file` on, `uvicorn.error` also reaches `ankimcp.log` (see "Logger naming"). Never reconfigure global logging in-process; attach handlers to named loggers instead. The vendored FastMCP constructor's `logging.basicConfig(...)` (no `force`, in `mcp/server/fastmcp/utilities/logging.py`) is a no-op inside Anki because the root logger already has a handler — re-check it on every SDK upgrade. Regression tests: `tests/unit/test_mcp_server_uvicorn_logging.py`.

### Imports Must Be Relative

All imports in this addon use **relative imports** (e.g., `from ....tool_decorator import Tool`). This is the Anki addon ecosystem standard — AnkiConnect does this too. Absolute imports (`from anki_mcp_server.config import ...`) break AnkiWeb installs because AnkiWeb uses the addon ID (`124672614/`) as the directory name, not the package name.

### Anki Scheduler API Pitfalls

- `col.sched.deck_due_tree()` — correct way to get deck stats (AnkiConnect pattern). Tree nodes have: `deck_id`, `name`, `new_count`, `learn_count`, `review_count`, `total_in_deck` (Anki 2.1.46+), `total_including_children`. `new_count`/`learn_count`/`review_count` are due-today counts that already include subdecks, after daily limits — sum them over top-level nodes only, never over every deck (that counts a subdeck once per ancestor). `total_in_deck` is the deck alone; `total_including_children` is the whole subtree, no limits
- `col.sched.answerCard(card, ease)` / `answer_card()` fail with `not at top of queue` unless the card is the next one in the built study queue (rslib `scheduler/queue/mod.rs`). `rate_card` therefore uses `col._backend.grade_now(card_ids=[...], rating=CardAnswer.<AGAIN|HARD|GOOD|EASY>)` (`from anki.scheduler.v3 import CardAnswer`) → `OpChanges` — the browser's "Grade Now", same signature 25.07.5 through 26.11. It is private Anki API, used here because no public answer path accepts a card that isn't at the top of the queue; any private Anki API needs the maintainer's approval. It runs the same answer logic (revlog, leech action, sibling burying) but records 0 ms answer time, skips the queue-position check and clears the study queues; the undo entry is "Grade Now". It also rates a suspended (queue -1) or buried (-2/-3) card, silently putting it back into learning/review and writing a revlog entry, which is why `rate_card` refuses those cards before calling it. The passed `Card` is not mutated — `card.load()` afterwards to read the post-answer `type`/`queue`/`due`/`ivl`.
- In a filtered deck a card's `due` is a position in that deck (from -100000), the real due is in `odue`, and a non-rescheduling deck forces `queue` to 2. Anything that reports or judges a card's HOME-DECK `due`/`queue` must go through `home_queue_and_due(type, queue, due, odid, odue)` in `primitives/essential/_home_schedule.py` (pure, no Anki imports; a card with `odid == 0` comes back unchanged) rather than read the raw columns. Exceptions: `rate_card` deliberately reports the card's actual next showing from the raw values after answering; `get_due_cards`' `queueType` is the study queue the card was served from, not its home queue; `cards_stats` reports the raw current `type`/`queue` as its description says, and only its `dueToday` is judged from the home state. The helper restores like rslib `remove_from_filtered_deck_restoring_queue`: `due = odue` if `odue != 0`; a non-negative queue is rebuilt from `type` (new → 0, review → 2, (re)learning → 1 if `due > 1_000_000_000` else 3); a negative one is kept. SQL over the whole card table keeps `odid = 0` in SQL and feeds the `odid != 0` rows through the helper (see `stats_resources.py`). After an answer, `due` is a unix timestamp for queues 1 and 4 and a day number (vs `col.sched.today`) for queues 2 and 3
- `col.sched.counts()` — returns (new, learning, review) for the **currently selected** deck
- `col.sched.counts_for_deck_today()` — does **NOT** work in modern Anki, silently returns wrong values
- Raw SQL (`col.db`) is acceptable for analytics/stats (revlog, card stats) — AnkiConnect does this too. For deck stats, always prefer `deck_due_tree()` over SQL.
- `col.sched.suspend_cards(ids)` → `OpChangesWithCount` (has `.count`), but `col.sched.unsuspend_cards(ids)` → `OpChanges` (no `.count`). Similar asymmetry: `set_due_date` and `schedule_cards_as_new` return `OpChanges`, not `OpChangesWithCount`.
- `col.tags.bulk_add(ids, tags)` and `col.tags.bulk_remove(ids, tags)` → `OpChangesWithCount`. `col.tags.clear_unused_tags()` → `OpChangesWithCount`. `col.tags.all()` → `list[str]`.
- `col.add_notes(requests: Iterable[AddNoteRequest])` → `OpChanges` — native batch API, single Rust backend call, atomic undo. Use `from anki.collection import AddNoteRequest`. Note IDs are assigned in-place on each `Note` object after the call. All-or-nothing at the backend level — pre-validate and filter before calling.

### Python Version Compatibility

- MCP Python SDK requires Python >= 3.10 (uses `match`/`case`, `X | Y` syntax) — hard blocker, no workaround
- Anki 25.02 and earlier: Python 3.9 (**not supported**)
- Anki 25.07+: Python 3.13 (supported)
- No Anki version ships Python 3.10/3.11/3.12 — went directly from 3.9 → 3.13
- `__init__.py` has an early version check that raises `ImportError` with a clear message on Python < 3.10

### Install Methods

Always test both install methods when making changes:
- `.ankiaddon` file (double-click or *Tools → Add-ons → Install from file...*)
- AnkiWeb code (`124672614`) — directory name is the addon ID, not the package name

### UI Freezes During Operations

Long operations (like `sync`) run synchronously on main thread and can freeze UI. This is acceptable for v1 - same behavior as AnkiConnect.

### Port Already in Use

Change port in Anki's addon config: *Tools → Add-ons → AnkiMCP Server → Config*

A port clash shows as `Status: error — cannot listen on <host>:<port>: <OS reason>` in the settings dialog and as `HTTP   : enabled (not running: cannot listen on <host>:<port>: <OS reason>)` in "Copy diagnostics" (the reason is the OS's `strerror`, e.g. `Address already in use` on macOS/Linux; Windows words it differently), and is logged at ERROR. It does not take the tunnel down: `_run_http_mode` binds the sockets itself (`_bind_http_sockets`, asyncio's `SO_REUSEADDR` semantics — not `uvicorn.Config.bind_socket()`, which sets it on Windows too and would let us bind a port another process is listening on), hands them to `uvicorn.Server.serve(sockets=...)` (asyncio calls `listen()` on them), and on a bind `OSError` (or `UnicodeError` for an unencodable host) — or a `SystemExit`/`Exception` out of `serve()` before uvicorn reports `started`, since uvicorn turns startup failures into `sys.exit` — records `McpServer.http_error` and keeps the loop alive on the same `_async_shutdown` wait tunnel-only mode uses.

### Restart Required for Config Changes

Port/host changes require Anki restart to take effect.
