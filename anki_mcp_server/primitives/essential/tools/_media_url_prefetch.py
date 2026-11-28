"""URL-source prefetch for the media tools (helper module: registers no tool).

``store_media_file`` declares ``@Tool(prefetch=download_url_source)``: on the
asyncio side, before the main-thread hop, a ``url`` source is replaced by the
bytes ``media_download.download_media`` fetched. Everything that needs the Qt
main thread (the add-on config) is read through one hop to a non-tool
handler, ``store_media_file.settings``.

Dependencies point one way: this module uses ``media_download``,
``media_validators``, the config and the decorator's types; nothing there
knows about it.
"""

from __future__ import annotations

import functools
from typing import Any, Callable, Optional

from ....config import Config
from ....handler_registry import register_handler
from ....handler_wrappers import HandlerError, _error_handler, _require_col
from ....media_download import (
    DownloadedMedia,
    DownloadSlots,
    HttpClientFactory,
    anki_http_client,
    download_media,
    limits_from_config,
)
from ....media_validators import (
    sanitize_media_filename,
    validate_media_filename_type,
    validate_media_url,
)
from ....tool_decorator import CallMainThread

SETTINGS_HANDLER = "store_media_file.settings"


def load_media_config() -> Config:
    """Load the add-on config. Main thread only: ``getConfig`` is not safe
    to call from a background thread."""
    from aqt import mw

    addon_package = __name__.split(".")[0]
    raw = mw.addonManager.getConfig(addon_package) or {}
    return Config.from_dict(raw)


register_handler(SETTINGS_HANDLER, _error_handler(_require_col(load_media_config)))


def validate_store_request(
    filename: str,
    data: Optional[str],
    path: Optional[str],
    url: object,
    config: Config,
) -> str:
    """Checks shared by every source; returns the sanitized filename."""
    sources_provided = sum(x is not None for x in [data, path, url])
    if sources_provided == 0:
        raise HandlerError(
            "Must provide exactly one of: data, path, or url",
            hint="Specify the file source using one of the three options",
        )
    if sources_provided > 1:
        raise HandlerError(
            "Must provide exactly one of: data, path, or url (got multiple)",
            hint="Only one source can be used at a time",
        )

    if not filename or not filename.strip():
        raise HandlerError("Filename cannot be empty")

    filename = sanitize_media_filename(filename)

    # MIME check on filename for all source types (path source gets additional
    # path-level validation in the tool)
    validate_media_filename_type(
        filename,
        allowed_types=config.media_allowed_types or None,
    )
    return filename


class UrlSourcePrefetch:
    """``@Tool`` prefetch step: download a ``url`` source off the main thread.

    Reads the add-on config on the main thread, runs the same checks the
    handler runs (so nothing is fetched before they pass), then downloads with
    the configured limits. The handler receives a ``DownloadedMedia`` in place
    of the URL and only writes it. ``slots`` is the process-wide cap on
    download workers; tests inject their own, and their own
    ``on_teardown_unavailable`` (None: the module's process-wide warning).

    Every HandlerError raised by the download step itself (URL syntax, SSRF
    validation, the download) carries the sanitized ``filename`` in its
    context; errors from the checks shared with the other sources are left as
    the handler would raise them.
    """

    def __init__(
        self,
        *,
        slots: Optional[DownloadSlots] = None,
        client_factory: HttpClientFactory = anki_http_client,
        on_teardown_unavailable: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.slots = slots if slots is not None else DownloadSlots()
        self.client_factory = client_factory
        self.on_teardown_unavailable = on_teardown_unavailable

    async def __call__(
        self, arguments: dict[str, Any], call_main_thread: CallMainThread
    ) -> dict[str, Any]:
        url = arguments.get("url")
        if url is None:
            return arguments

        config: Config = await call_main_thread(SETTINGS_HANDLER, {})
        filename = validate_store_request(
            arguments["filename"], arguments.get("data"), arguments.get("path"), url, config
        )
        options: dict[str, Any] = {}
        if self.on_teardown_unavailable is not None:
            options["on_teardown_unavailable"] = self.on_teardown_unavailable
        try:
            content = await download_media(
                url,
                limits=limits_from_config(config),
                validate_url=functools.partial(
                    validate_media_url,
                    allowed_hosts=config.media_allowed_hosts or None,
                ),
                slots=self.slots,
                client_factory=self.client_factory,
                **options,
            )
        except HandlerError as e:
            e.data.setdefault("filename", filename)
            raise
        return {**arguments, "url": DownloadedMedia(content)}


# The one process-wide instance: its DownloadSlots is the in-flight cap.
download_url_source = UrlSourcePrefetch()
