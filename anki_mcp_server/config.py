"""Configuration management for AnkiMCP Server addon.

This module provides configuration dataclass and manager for persisting
addon settings using Anki's built-in configuration system.
"""

from dataclasses import dataclass, field, asdict
from typing import Callable, List


@dataclass
class Config:
    """
    Addon configuration.

    All fields have sensible defaults - addon works without any configuration.
    Users can configure everything via GUI or by editing JSON directly.
    """

    # HTTP settings
    http_enabled: bool = True
    http_port: int = 3141
    http_host: str = "127.0.0.1"
    http_path: str = ""

    # Optional shared API key for the HTTP transport (AnkiConnect-style).
    # When non-empty, the HTTP transport requires every request to carry an
    # "Authorization: Bearer <key>" header matching this value (constant-time
    # compared). Empty string = auth DISABLED (default; preserves current
    # behavior). Only affects the HTTP transport; the tunnel does its own OAuth.
    http_api_key: str = ""

    # Extra Host/Origin header values allowed by DNS-rebinding protection,
    # on top of the built-in loopback allowlist (127.0.0.1/localhost/[::1]).
    # Use these when exposing the HTTP transport through a tunnel or reverse
    # proxy that rewrites Host/Origin (e.g. ["myapp.ngrok.io"] /
    # ["https://myapp.example"]). Empty = loopback-only (the secure default).
    http_allowed_hosts: List[str] = field(default_factory=list)
    http_allowed_origins: List[str] = field(default_factory=list)

    # CORS settings (list of allowed origins, empty = CORS disabled)
    # Example: ["https://inspector.example.com", "http://localhost:5173"]
    # Use ["*"] to allow all origins (not recommended for production)
    cors_origins: List[str] = field(default_factory=list)

    # CORS expose headers (headers browser JavaScript can read from responses)
    cors_expose_headers: List[str] = field(
        default_factory=lambda: ["mcp-protocol-version"]
    )

    # Tool filtering (list of tool names to disable). The retired
    # multi-action names ("card_management:bury", ...) still work as
    # deprecated aliases -- see TOOL_ALIASES in tool_decorator.py.
    # Example: ["get_fsrs_params", "card_bury", "card_unbury"]
    disabled_tools: List[str] = field(default_factory=list)

    # Opt-in allow-list for destructive tools (hidden by default).
    # Exact match on the tool name. disabled_tools still applies on top.
    enabled_destructive_tools: List[str] = field(default_factory=list)

    # Opt-in allow-list for opt-in tools (hidden by default, same
    # exact-match syntax as enabled_destructive_tools).
    # Unlike destructive, opt-in tools aren't necessarily dangerous -- this is
    # for new/experimental surface area the operator must explicitly enable.
    # Example: ["gui_answer_card", "gui_deck_review"]
    enabled_opt_in_tools: List[str] = field(default_factory=list)

    # Batch operation limits
    # Maximum notes per add_notes / update_notes / change_note_type /
    # delete_notes / notes_info call (default 100)
    max_notes_per_batch: int = 100

    # Tunnel settings
    tunnel_server_url: str = "wss://tunnel.ankimcp.ai"
    tunnel_client_id: str = "ankimcp-cli"

    # How the tunnel (WebSocket and login) reaches the relay:
    #   "auto" - follow the system/environment proxy, HTTP(S) proxies only
    #   "none" - always connect directly
    #   "http://host:port" (or https://, optionally user:password@) - that proxy
    # SOCKS proxies are not supported. Takes effect after an Anki restart.
    tunnel_proxy: str = "auto"

    # Media security settings
    # Restrict file path imports to this directory (empty = no restriction, any directory allowed)
    # Example: "/Users/me/anki-media"
    media_import_dir: str = ""

    # Additional MIME types to allow beyond image/audio/video
    # Example: ["application/pdf", "application/zip"]
    media_allowed_types: List[str] = field(default_factory=list)

    # Hosts/IPs allowed to bypass private network blocking for URL imports
    # Example: ["192.168.1.50", "my-nas.local"]
    media_allowed_hosts: List[str] = field(default_factory=list)

    # Largest file a URL import may download, in megabytes (1 MB = 1,048,576
    # bytes). Larger responses are refused (by Content-Length up front, or as
    # soon as the body passes the limit).
    media_max_download_mb: float = 50

    # Total time a URL import may take, in seconds, covering DNS checks,
    # redirects and the whole body -- not just one socket read. Keep it well
    # below 25: over the tunnel a tool call that takes longer than the
    # tunnel's 25 s response timeout is reported to the client as failed,
    # although the file may still be stored.
    media_download_timeout_seconds: float = 20

    # General

    # Show the "AnkiMCP Server Settings..." item in Anki's Tools menu. Set false
    # to hide it (takes effect after an Anki restart). Note: hiding it while also
    # disabling show_toolbar_indicator leaves no in-app way to open the settings
    # dialog.
    show_settings_menu_item: bool = True

    # Show the persistent "● AnkiMCP" tunnel-status indicator in Anki's top
    # toolbar. Set false to hide it (takes effect after an Anki restart).
    show_toolbar_indicator: bool = True

    # Show a brief, non-modal tooltip in Anki's UI when an MCP-triggered sync
    # starts and finishes. Gives the local user visual feedback for syncs that
    # otherwise run silently (the async sync job model has no GUI of its own).
    # Set false to suppress these tooltips.
    show_sync_tooltip: bool = True

    # Delay server startup until 500 ms after the profile opens, so Anki can
    # finish rendering its main window before tools are registered and uvicorn
    # starts. Off by default to preserve the historical immediate startup.
    defer_startup: bool = False

    # Optional rotating file logging for diagnostics. When true, the addon
    # writes a log to user_files/ankimcp.log (rotating, ~1MB x 3 backups) and
    # records a startup diagnostics snapshot (versions + loaded-module
    # provenance). Secrets (API key, OAuth tokens, Bearer tokens, URL
    # user:password@ parts such as proxy credentials) are redacted
    # before they reach disk. Opt-in (default false); takes effect on restart.
    log_to_file: bool = False

    def is_valid(self) -> tuple[bool, str]:
        """
        Check if config is valid.

        Returns:
            Tuple of (is_valid, error_message). If valid, error_message is empty string.

        Examples:
            >>> config = Config(http_port=80)
            >>> config.is_valid()
            (True, '')

            >>> config = Config(http_port=70000)
            >>> config.is_valid()
            (False, 'Port must be between 1 and 65535')
        """
        if not (1 <= self.http_port <= 65535):
            return False, "Port must be between 1 and 65535"
        return True, ""

    def to_dict(self) -> dict:
        """
        Convert to dict for Anki's config storage.

        Returns:
            Dictionary representation of config suitable for JSON serialization.
        """
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Config":
        """
        Create from dict, using defaults for missing keys.

        Only includes keys that are actual dataclass fields, ignoring
        any extra keys in the input dict. This provides forward compatibility
        if we remove fields in future versions.

        Args:
            data: Dictionary with config values (typically from JSON).

        Returns:
            Config instance with provided values merged with defaults.

        Examples:
            >>> Config.from_dict({"http_port": 8080})
            Config(http_enabled=True, http_port=8080, ...)

            >>> Config.from_dict({"unknown_field": "ignored"})
            Config(http_enabled=True, ...)  # Uses all defaults
        """
        return cls(
            **{k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        )


def get_max_notes_per_batch() -> int:
    """Read max_notes_per_batch from the addon config, falling back to the default.

    Shared by batch tools (add_notes, update_notes, change_note_type). Imports
    aqt at runtime so pure-logic tests can import this module without Anki
    installed.

    Note: ``__name__.split(".")[0]`` resolves to the addon's top-level package
    name (on AnkiWeb installs that is the addon ID directory, e.g. "124672614"),
    which is exactly what ``mw.addonManager.getConfig()`` expects. This works
    from any module inside the addon package.
    """
    try:
        from aqt import mw

        raw = mw.addonManager.getConfig(__name__.split(".")[0]) or {}
        return Config.from_dict(raw).max_notes_per_batch
    except Exception:
        # Dataclass default is the single source of truth for the fallback.
        return Config().max_notes_per_batch


def get_show_sync_tooltip() -> bool:
    """Read show_sync_tooltip from the addon config, falling back to the default.

    Mirrors :func:`get_max_notes_per_batch` -- imports aqt at runtime so
    pure-logic tests can import this module without Anki installed, and uses the
    same ``__name__.split(".")[0]`` addon-name resolution (see that function's
    docstring for the rationale). Any failure returns the dataclass default so a
    config read can never raise into the caller.
    """
    try:
        from aqt import mw

        raw = mw.addonManager.getConfig(__name__.split(".")[0]) or {}
        return Config.from_dict(raw).show_sync_tooltip
    except Exception:
        # Dataclass default is the single source of truth for the fallback.
        return Config().show_sync_tooltip


class ConfigManager:
    """
    Manages configuration persistence.

    Uses Anki's addon config system which stores data in:
    - Default values: config.json (shipped with addon)
    - User values: meta.json (auto-managed by Anki)

    The manager handles loading, saving, and change notifications.
    """

    def __init__(self, addon_name: str):
        """
        Initialize config manager.

        Args:
            addon_name: Name of the addon (usually __name__ of the main module).
        """
        self._addon_name = addon_name
        self._listeners: list[Callable[[Config], None]] = []

    def load(self) -> Config:
        """
        Load config, merging defaults with user overrides.

        Imports aqt at runtime to allow testing without Anki installation.

        Returns:
            Config instance with current settings.
        """
        from aqt import mw

        raw = mw.addonManager.getConfig(self._addon_name) or {}
        return Config.from_dict(raw)

    def save(self, config: Config) -> None:
        """
        Save config and notify listeners.

        Imports aqt at runtime to allow testing without Anki installation.

        Args:
            config: Config instance to persist.
        """
        from aqt import mw

        mw.addonManager.writeConfig(self._addon_name, config.to_dict())
        for listener in self._listeners:
            listener(config)

    def on_change(self, callback: Callable[[Config], None]) -> None:
        """
        Register callback for config changes.

        Callback will be invoked after config is saved to disk,
        allowing components to react to configuration updates.

        Args:
            callback: Function that accepts a Config instance.

        Examples:
            >>> manager = ConfigManager("ankimcp")
            >>> manager.on_change(lambda cfg: print(f"Port changed to {cfg.http_port}"))
        """
        self._listeners.append(callback)

    def get_default(self) -> Config:
        """
        Get default config (ignores user changes).

        Returns:
            Config instance with all default values.
        """
        return Config()
