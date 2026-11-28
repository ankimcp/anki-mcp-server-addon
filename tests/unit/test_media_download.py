"""Unit tests for ``anki_mcp_server.media_download`` against local HTTP servers.

See ``media_servers.py`` for the client (Anki's ``HttpClient`` or a
``requests`` stand-in of the same shape) and the routes.

The servers live on loopback, which the SSRF check blocks by default, so most
tests pass the REAL ``validate_media_url`` with ``allowed_hosts=["127.0.0.1"]``
-- the operator allow-list -- rather than weakening anything in production
code. Parser-differential tests inject a validator that allows only a
made-up public host, so no DNS is needed.

Timing: limits are short (well under a second) and every elapsed-time check is
a generous upper bound that only fails if a limit was not enforced at all
(e.g. a trickling server would otherwise hold the call for minutes).
"""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import socket
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

import pytest
import requests

from anki_mcp_server import media_download
from anki_mcp_server.config import Config
from anki_mcp_server.handler_wrappers import HandlerError
from anki_mcp_server.media_download import (
    MAX_CONCURRENT_DOWNLOADS,
    DownloadedMedia,
    DownloadLimits,
    DownloadSlots,
    MediaDownloader,
    MediaDownloadBusyError,
    MediaDownloadError,
    MediaDownloadTimeoutError,
    MediaDownloadTooLargeError,
    MediaDownloadTruncatedError,
    MediaHttpStatusError,
    MediaRedirectBlockedError,
    MediaRedirectMalformedError,
    MediaUrlMalformedError,
    WarnOnce,
    download_media,
    limits_from_config,
    prepare_url,
    validate_media_download_limits,
)
from anki_mcp_server.media_validators import (
    MediaUrlBlockedError,
    MediaUrlSchemeError,
    validate_media_url,
)

from .media_servers import (  # noqa: F401 -- serve is a fixture
    GENEROUS_BOUND,
    REQUIRE_ANKI_HTTPCLIENT,
    SERVER_HOLD,
    body,
    chunked,
    chunked_endless,
    chunked_truncated,
    client_factory,
    endless,
    header_trickle,
    huge_declared_length,
    redirect,
    serve,
    slow_first_byte,
    trickle,
    truncated,
    wait_until,
)

_ADDON_DIR = Path(__file__).resolve().parent.parent.parent / "anki_mcp_server"

ALLOW_LOOPBACK = functools.partial(validate_media_url, allowed_hosts=["127.0.0.1"])
PUBLIC_HOST = "public.example"


def allow_only_public_host(url: str) -> None:
    """Validator that trusts PUBLIC_HOST (no DNS) and blocks every other host."""
    if urllib.parse.urlsplit(url).hostname != PUBLIC_HOST:
        raise MediaUrlBlockedError()


def limits(**overrides: Any) -> DownloadLimits:
    values: dict[str, Any] = {"max_bytes": 1024 * 1024, "timeout_seconds": 5.0}
    values.update(overrides)
    return DownloadLimits(**values)


def fetch(
    url: str,
    lim: DownloadLimits | None = None,
    validate: Callable[[str], object] = ALLOW_LOOPBACK,
    factory: Callable[[], Any] = client_factory,
) -> bytes:
    lim = lim or limits()
    downloader = MediaDownloader(client_factory=factory, validate_url=validate, limits=lim)
    return downloader.fetch(url, time.monotonic() + lim.timeout_seconds)


async def download(url: str, slots: DownloadSlots | None = None, **kwargs: Any) -> bytes:
    kwargs.setdefault("limits", limits())
    kwargs.setdefault("validate_url", ALLOW_LOOPBACK)
    kwargs.setdefault("client_factory", client_factory)
    return await download_media(url, slots=slots or DownloadSlots(), **kwargs)


def unused_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------

class TestSuccess:
    def test_client_under_test(self) -> None:
        client = client_factory()
        try:
            module = type(client).__module__
            print(f"media download tests use {type(client).__qualname__} from {module}")
            if REQUIRE_ANKI_HTTPCLIENT:
                assert module == "anki.httpclient"
        finally:
            client.close()

    def test_returns_the_body(self, serve) -> None:
        payload = bytes(range(256)) * 40
        server = serve({"/img.png": body(payload)})
        assert fetch(server.url("/img.png")) == payload

    def test_body_without_content_length(self, serve) -> None:
        payload = b"y" * 5000
        server = serve({"/img.png": body(payload, content_length=False)})
        assert fetch(server.url("/img.png")) == payload

    def test_chunked_body(self, serve) -> None:
        server = serve({"/img.png": chunked([b"hello ", b"chunked ", b"world"])})
        assert fetch(server.url("/img.png")) == b"hello chunked world"

    def test_asks_for_an_uncompressed_body(self, serve) -> None:
        server = serve({"/img.png": body(b"abc")})
        fetch(server.url("/img.png"))
        _path, headers = server.requests[0]
        assert headers.get("Accept-Encoding") == "identity"

    @pytest.mark.asyncio
    async def test_download_media_returns_the_body(self, serve) -> None:
        payload = b"z" * 70000
        server = serve({"/img.png": body(payload)})
        slots = DownloadSlots()
        assert await download(server.url("/img.png"), slots) == payload
        assert await wait_until(lambda: slots.in_flight == 0)


# ---------------------------------------------------------------------------
# The validated URL is the URL that is sent (parser differentials)
# ---------------------------------------------------------------------------

class TestValidatedUrlIsSentUrl:
    @pytest.mark.parametrize(
        "template",
        [
            "http://127.0.0.1:{port}\\@public.example/x.png",
            "http://127.0.0.1:{port}\\@public.example:8080/x.png",
        ],
        ids=["backslash", "backslash_with_port"],
    )
    def test_backslash_authority_is_refused(self, serve, template: str) -> None:
        # urllib.parse reads the host as public.example, requests connects to
        # 127.0.0.1: the validator must never be asked about the wrong host.
        server = serve({"/x.png": body(b"private")})
        with pytest.raises(MediaUrlMalformedError) as excinfo:
            fetch(template.format(port=server.port), validate=allow_only_public_host)
        assert excinfo.value.code == "validation_error"
        assert excinfo.value.message == "Malformed or ambiguous URL"
        assert server.requests == []

    def test_backslash_redirect_target_is_refused(self, serve) -> None:
        server = serve({"/secret": body(b"private")})
        sneaky = f"http://127.0.0.1:{server.port}\\@{PUBLIC_HOST}/secret"
        server.routes["/r"] = redirect(sneaky)
        first = server.url("/r")

        def validate(url: str) -> None:
            if url != first:
                allow_only_public_host(url)

        with pytest.raises(MediaRedirectMalformedError) as excinfo:
            fetch(first, validate=validate)
        assert excinfo.value.code == "validation_error"
        assert server.paths() == ["/r"]

    def test_idna_host_is_validated_in_the_form_requests_sends(self) -> None:
        seen: list[str] = []

        def recording(url: str) -> None:
            seen.append(url)
            raise MediaUrlBlockedError()

        with pytest.raises(MediaUrlBlockedError):
            fetch("http://faß.de/x.png", validate=recording)
        # IDNA2008 (requests), not the stdlib's IDNA2003 "fass.de".
        assert seen == ["http://xn--fa-hia.de/x.png"]

    @pytest.mark.parametrize(
        "template",
        [
            "http://127.0.0.%31:{port}/x.png",
            "http://127.0.0.1:{port}/a\tb.png",
            "http://127.0.0.1:{port}/a b.png",
            "http:\\\\127.0.0.1:{port}/x.png",
            "http://[fe80::1%25lo0]:{port}/x.png",
            "http://☃.example/x.png",
        ],
        ids=["percent_in_host", "tab", "space", "no_double_slash", "ipv6_zone_id", "invalid_idna"],
    )
    def test_ambiguous_urls_are_refused_before_validation(self, serve, template: str) -> None:
        server = serve({"/x.png": body(b"abc")})
        validated: list[str] = []
        with pytest.raises(MediaUrlMalformedError) as excinfo:
            fetch(template.format(port=server.port), validate=validated.append)
        assert "xn--" in (excinfo.value.hint or "")
        assert validated == []
        assert server.requests == []

    def test_the_validated_url_is_exactly_the_url_requested(self, serve) -> None:
        server = serve({"/img.png": body(b"abc")})
        validated: list[str] = []
        requested: list[str] = []

        def recording(url: str) -> None:
            validated.append(url)
            ALLOW_LOOPBACK(url)

        def recording_factory() -> Any:
            client = client_factory()
            original_get = client.get

            def get(url: str, headers: dict[str, str] | None = None) -> Any:
                requested.append(url)
                return original_get(url, headers)

            client.get = get
            return client

        url = f"HTTP://127.0.0.1:{server.port}/img.png"
        assert fetch(url, validate=recording, factory=recording_factory) == b"abc"
        assert validated == requested == [server.url("/img.png")]

    def test_non_http_scheme_keeps_its_specific_error(self) -> None:
        with pytest.raises(MediaUrlSchemeError):
            prepare_url("file:///etc/passwd")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url, error",
        [
            ("ftp://example.com/x.png", MediaUrlSchemeError),
            ("http://127.0.0.1\\@example.com/x.png", MediaUrlMalformedError),
        ],
        ids=["scheme", "malformed"],
    )
    async def test_url_errors_win_over_a_busy_cap(self, url: str, error: type) -> None:
        slots = DownloadSlots(limit=0)
        with pytest.raises(error):
            await download(url, slots)
        with pytest.raises(MediaDownloadBusyError):
            await download("http://127.0.0.1/x.png", slots)


# ---------------------------------------------------------------------------
# Size cap
# ---------------------------------------------------------------------------

class TestSizeCap:
    def test_declared_length_over_the_cap_is_refused_before_reading(self, serve) -> None:
        # The server never sends the body: only an up-front Content-Length
        # check can fail this as too large instead of timing out.
        server = serve({"/big": huge_declared_length})
        start = time.monotonic()
        with pytest.raises(MediaDownloadTooLargeError) as excinfo:
            fetch(server.url("/big"), limits(max_bytes=1024, timeout_seconds=GENEROUS_BOUND))
        assert time.monotonic() - start < GENEROUS_BOUND
        assert excinfo.value.code == "limit_exceeded"
        assert excinfo.value.message == "File is larger than the 1 KB download limit"

    def test_body_over_the_cap_with_content_length(self, serve) -> None:
        server = serve({"/big": body(b"x" * 4096)})
        with pytest.raises(MediaDownloadTooLargeError):
            fetch(server.url("/big"), limits(max_bytes=1024))

    def test_endless_body_without_content_length_stops_at_the_cap(self, serve) -> None:
        server = serve({"/stream": endless})
        start = time.monotonic()
        with pytest.raises(MediaDownloadTooLargeError):
            fetch(server.url("/stream"), limits(max_bytes=64 * 1024, timeout_seconds=GENEROUS_BOUND))
        assert time.monotonic() - start < GENEROUS_BOUND

    def test_endless_chunked_body_stops_at_the_cap(self, serve) -> None:
        server = serve({"/stream": chunked_endless})
        start = time.monotonic()
        with pytest.raises(MediaDownloadTooLargeError):
            fetch(server.url("/stream"), limits(max_bytes=64 * 1024, timeout_seconds=GENEROUS_BOUND))
        assert time.monotonic() - start < GENEROUS_BOUND

    def test_chunked_body_under_the_cap_is_accepted(self, serve) -> None:
        server = serve({"/edge": chunked([b"x" * 512, b"y" * 512])})
        assert fetch(server.url("/edge"), limits(max_bytes=1024)) == b"x" * 512 + b"y" * 512

    def test_body_exactly_at_the_cap_is_accepted(self, serve) -> None:
        server = serve({"/edge": body(b"x" * 1024)})
        assert fetch(server.url("/edge"), limits(max_bytes=1024)) == b"x" * 1024


# ---------------------------------------------------------------------------
# Deadline
# ---------------------------------------------------------------------------

class TestDeadline:
    def test_worker_stops_a_trickling_body_at_the_deadline(self, serve) -> None:
        # Each byte arrives well inside the socket timeout, so only the total
        # deadline can end this; the full body would take ~83 minutes.
        server = serve({"/slow": trickle})
        start = time.monotonic()
        with pytest.raises(MediaDownloadTimeoutError):
            fetch(server.url("/slow"), limits(timeout_seconds=0.5, read_timeout_seconds=5.0))
        assert time.monotonic() - start < GENEROUS_BOUND

    @pytest.mark.asyncio
    async def test_download_media_times_out_a_trickling_body(self, serve) -> None:
        server = serve({"/slow": trickle})
        start = time.monotonic()
        with pytest.raises(MediaDownloadTimeoutError):
            await download(server.url("/slow"), limits=limits(timeout_seconds=0.5, read_timeout_seconds=5.0))
        assert time.monotonic() - start < GENEROUS_BOUND

    @pytest.mark.asyncio
    async def test_slow_first_byte_times_out(self, serve) -> None:
        server = serve({"/silent": slow_first_byte})
        start = time.monotonic()
        with pytest.raises(MediaDownloadTimeoutError):
            await download(server.url("/silent"), limits=limits(timeout_seconds=0.5))
        assert time.monotonic() - start < GENEROUS_BOUND

    def test_silent_server_hits_the_per_read_timeout(self, serve) -> None:
        server = serve({"/silent": slow_first_byte})
        start = time.monotonic()
        with pytest.raises(MediaDownloadError) as excinfo:
            fetch(server.url("/silent"), limits(timeout_seconds=SERVER_HOLD, read_timeout_seconds=0.3))
        assert time.monotonic() - start < GENEROUS_BOUND
        assert "sent nothing" in excinfo.value.message

    @pytest.mark.asyncio
    async def test_waiting_stops_at_the_deadline_while_the_worker_is_blocked(self, serve) -> None:
        # The validator stands in for a DNS lookup with no timeout: the worker
        # stays in it until the test releases it, far past the 0.3 s deadline.
        # The awaiting side must return while the worker is still blocked, and
        # the worker must not contact the server once it is released.
        server = serve({"/img.png": body(b"abc")})
        release = threading.Event()
        validator_returned = threading.Event()
        slots = DownloadSlots()

        def stuck_validator(url: str) -> None:
            release.wait(GENEROUS_BOUND)
            validator_returned.set()

        with pytest.raises(MediaDownloadTimeoutError):
            await download(
                server.url("/img.png"), slots,
                limits=limits(timeout_seconds=0.3), validate_url=stuck_validator,
            )
        assert not validator_returned.is_set(), "awaited the blocked worker instead of the deadline"
        assert slots.in_flight == 1

        release.set()
        assert await wait_until(lambda: slots.in_flight == 0)
        assert server.requests == []


# ---------------------------------------------------------------------------
# Teardown of abandoned downloads and the in-flight cap
# ---------------------------------------------------------------------------

class TestAbandonedWorkers:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("route", [header_trickle, trickle], ids=["header_trickle", "body_trickle"])
    async def test_abandoned_worker_exits_promptly(self, serve, route) -> None:
        # The header trickle never goes silent and never finishes its headers:
        # without teardown the worker would sit in one socket read for ~55
        # minutes (64 KiB header line at 20 bytes/s).
        server = serve({"/slow": route})
        slots = DownloadSlots()
        with pytest.raises(MediaDownloadTimeoutError):
            await download(server.url("/slow"), slots, limits=limits(timeout_seconds=0.5))
        abandoned_at = time.monotonic()
        assert await wait_until(lambda: slots.in_flight == 0), "worker did not exit after teardown"
        assert time.monotonic() - abandoned_at < GENEROUS_BOUND

    @pytest.mark.asyncio
    async def test_cancelled_download_is_torn_down(self, serve) -> None:
        server = serve({"/slow": header_trickle})
        slots = DownloadSlots()
        task = asyncio.ensure_future(download(server.url("/slow"), slots, limits=limits(timeout_seconds=SERVER_HOLD)))
        assert await wait_until(lambda: len(server.requests) == 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await wait_until(lambda: slots.in_flight == 0), "worker did not exit after cancellation"

    @pytest.mark.asyncio
    async def test_cap_refuses_the_next_download(self, serve) -> None:
        server = serve({"/slow": slow_first_byte, "/img.png": body(b"abc")})
        slots = DownloadSlots(limit=2)
        tasks = [
            asyncio.ensure_future(download(server.url("/slow"), slots, limits=limits(timeout_seconds=SERVER_HOLD)))
            for _ in range(2)
        ]
        try:
            assert await wait_until(lambda: len(server.requests) == 2)
            with pytest.raises(MediaDownloadBusyError) as excinfo:
                await download(server.url("/img.png"), slots)
            assert excinfo.value.code == "limit_exceeded"
            assert server.paths() == ["/slow", "/slow"]
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        assert await wait_until(lambda: slots.in_flight == 0)
        assert await download(server.url("/img.png"), slots) == b"abc"

    @pytest.mark.asyncio
    async def test_abandoned_worker_keeps_its_slot_until_it_exits(self, serve) -> None:
        server = serve({"/img.png": body(b"abc")})
        slots = DownloadSlots(limit=1)
        release = threading.Event()

        def stuck_validator(url: str) -> None:
            release.wait(5.0)

        try:
            with pytest.raises(MediaDownloadTimeoutError):
                await download(
                    server.url("/img.png"), slots,
                    limits=limits(timeout_seconds=0.2), validate_url=stuck_validator,
                )
            assert slots.in_flight == 1
            with pytest.raises(MediaDownloadBusyError):
                await download(server.url("/img.png"), slots)
        finally:
            release.set()
        assert await wait_until(lambda: slots.in_flight == 0)
        assert await download(server.url("/img.png"), slots) == b"abc"

    def test_default_cap(self) -> None:
        assert DownloadSlots().limit == MAX_CONCURRENT_DOWNLOADS == 4

    @pytest.mark.asyncio
    async def test_worker_start_failure_releases_the_slot(self, monkeypatch) -> None:
        def cannot_start(func: Any, on_exit: Any) -> Any:
            raise RuntimeError("can't start new thread")

        monkeypatch.setattr(media_download, "_start_worker", cannot_start)
        slots = DownloadSlots(limit=1)
        with pytest.raises(RuntimeError, match="can't start new thread"):
            await download("http://127.0.0.1/img.png", slots)
        assert slots.in_flight == 0


class _OpaqueAdapter(requests.adapters.BaseAdapter):
    """A transport adapter without the urllib3 internals teardown hooks into."""

    def __init__(self) -> None:
        super().__init__()
        self._inner = requests.adapters.HTTPAdapter()

    def send(self, request: Any, **kwargs: Any) -> Any:
        return self._inner.send(request, **kwargs)

    def close(self) -> None:
        self._inner.close()


def opaque_client_factory() -> Any:
    client = client_factory()
    for prefix in ("http://", "https://"):
        client.session.mount(prefix, _OpaqueAdapter())
    return client


class TestTeardownUnavailable:
    def test_download_still_works_and_warns_once(self, serve, caplog) -> None:
        server = serve({"/img.png": body(b"abc")})
        warn = WarnOnce("teardown unavailable: missing %s")
        downloader = MediaDownloader(
            client_factory=opaque_client_factory,
            validate_url=ALLOW_LOOPBACK,
            limits=limits(),
            on_teardown_unavailable=warn,
        )
        with caplog.at_level(logging.WARNING, logger="anki_mcp_server.media_download"):
            for _ in range(2):
                assert downloader.fetch(server.url("/img.png"), time.monotonic() + 5.0) == b"abc"
        warnings = [r.getMessage() for r in caplog.records if "teardown unavailable" in r.getMessage()]
        assert len(warnings) == 1
        assert "_OpaqueAdapter.proxy_manager_for" in warnings[0]
        assert "_OpaqueAdapter.poolmanager" in warnings[0]


# ---------------------------------------------------------------------------
# Redirects
# ---------------------------------------------------------------------------

class TestRedirects:
    @pytest.mark.parametrize(
        "target",
        [
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/img.png",
            "http://[::1]/img.png",
            "file:///etc/passwd",
            "//169.254.169.254/latest/meta-data/",
        ],
        ids=["link_local_metadata", "private_v4", "loopback_v6", "file_scheme", "scheme_relative"],
    )
    def test_redirect_to_a_blocked_target_is_refused(self, serve, caplog, target: str) -> None:
        server = serve({"/r": redirect(target)})
        with caplog.at_level(logging.WARNING, logger="anki_mcp_server.media_download"):
            with pytest.raises(MediaRedirectBlockedError) as excinfo:
                fetch(server.url("/r"))
        assert excinfo.value.code == "validation_error"
        assert server.paths() == ["/r"]
        assert any("redirect refused" in r.getMessage() for r in caplog.records)

    def test_redirect_to_loopback_is_refused_without_the_allow_list(self, serve) -> None:
        # The first URL is let through by an injected validator; the real
        # validator (no allow-list) then refuses the loopback redirect target.
        server = serve({"/r": redirect("/img.png"), "/img.png": body(b"secret")})
        first = server.url("/r")

        def validate(url: str) -> None:
            if url != first:
                validate_media_url(url)

        with pytest.raises(MediaRedirectBlockedError):
            fetch(first, validate=validate)
        assert server.paths() == ["/r"]

    def test_redirect_chain_is_followed_and_every_hop_is_checked_first(self, serve) -> None:
        final = serve({"/c.png": body(b"final")})
        start = serve({
            "/a": redirect("/b", hold_body=True),
            "/b": redirect(final.url("/c.png"), status=301),
        })
        seen: list[tuple[str, int]] = []

        def recording(url: str) -> None:
            seen.append((url, len(start.requests) + len(final.requests)))
            ALLOW_LOOPBACK(url)

        result = fetch(start.url("/a"), limits(timeout_seconds=GENEROUS_BOUND), validate=recording)

        assert result == b"final"
        # Each target was validated before any request reached it.
        assert seen == [
            (start.url("/a"), 0),
            (start.url("/b"), 1),
            (final.url("/c.png"), 2),
        ]

    def test_too_many_redirects(self, serve) -> None:
        server = serve({"/loop": redirect("/loop")})
        with pytest.raises(MediaDownloadError) as excinfo:
            fetch(server.url("/loop"), limits(max_redirects=3))
        assert "Too many redirects" in excinfo.value.message
        assert len(server.requests) == 4


# ---------------------------------------------------------------------------
# Failures
# ---------------------------------------------------------------------------

class TestFailures:
    def test_http_error_status(self, serve) -> None:
        server = serve({})
        with pytest.raises(MediaHttpStatusError) as excinfo:
            fetch(server.url("/missing.png"))
        assert excinfo.value.message == "HTTP error downloading file: 404 Not Found"

    def test_connection_refused_is_not_a_timeout(self) -> None:
        with pytest.raises(MediaDownloadError) as excinfo:
            fetch(f"http://127.0.0.1:{unused_port()}/img.png")
        assert not isinstance(excinfo.value, MediaDownloadTimeoutError)
        assert excinfo.value.message == "Failed to download file: could not connect to the server"

    def test_initial_url_is_validated_before_any_request(self, serve) -> None:
        server = serve({"/img.png": body(b"abc")})
        with pytest.raises(HandlerError):
            fetch(server.url("/img.png"), validate=validate_media_url)
        assert server.requests == []

    def test_compressed_response_is_refused(self, serve) -> None:
        server = serve({"/img.png": body(b"\x1f\x8b", headers={"Content-Encoding": "gzip"})})
        with pytest.raises(MediaDownloadError) as excinfo:
            fetch(server.url("/img.png"))
        assert "compressed" in excinfo.value.message

    @pytest.mark.parametrize("route", [truncated, chunked_truncated], ids=["content_length", "chunked"])
    def test_truncated_body(self, serve, route) -> None:
        server = serve({"/img.png": route})
        with pytest.raises(MediaDownloadTruncatedError) as excinfo:
            fetch(server.url("/img.png"))
        assert "cut short" in excinfo.value.message

    def test_url_credentials_never_reach_the_error(self) -> None:
        url = f"http://user:hunter2@127.0.0.1:{unused_port()}/img.png"
        with pytest.raises(MediaDownloadError) as excinfo:
            fetch(url)
        error = excinfo.value
        assert "hunter2" not in error.message
        assert "hunter2" not in str(error.data)
        assert "hunter2" not in (error.hint or "")


# ---------------------------------------------------------------------------
# Logs never carry query strings or credentials
# ---------------------------------------------------------------------------

_QUERY_SECRET = "SEKRET-QUERY-7f3a"
_USER_SECRET = "SEKRET-PASS-91bc"


def _secret_url(base: str, path: str) -> str:
    host = base.split("://", 1)[1]
    return f"http://alice:{_USER_SECRET}@{host}{path}?X-Amz-Signature={_QUERY_SECRET}#frag"


def _assert_no_secret_logged(records: list[logging.LogRecord]) -> None:
    # Only the add-on's own loggers: urllib3's DEBUG request line is outside
    # this module's control.
    ours = [r for r in records if r.name.startswith("anki_mcp_server")]
    for record in ours:
        text = record.getMessage() + (record.exc_text or "")
        assert _QUERY_SECRET not in text, text
        assert _USER_SECRET not in text, text
        assert "alice" not in text, text


class TestLogsCarryNoSecrets:
    @pytest.fixture(autouse=True)
    def _capture(self, caplog):
        caplog.set_level(logging.DEBUG, logger="anki_mcp_server")
        self.caplog = caplog

    def test_success(self, serve) -> None:
        server = serve({"/img.png": body(b"abc")})
        assert fetch(_secret_url(server.url(""), "/img.png")) == b"abc"
        _assert_no_secret_logged(self.caplog.records)

    def test_blocked_redirect(self, serve) -> None:
        server = serve({})
        server.routes["/r"] = redirect(f"http://169.254.169.254/x?token={_QUERY_SECRET}")
        with pytest.raises(MediaRedirectBlockedError):
            fetch(_secret_url(server.url(""), "/r"))
        assert any("redirect refused" in r.getMessage() for r in self.caplog.records)
        _assert_no_secret_logged(self.caplog.records)

    def test_http_error(self, serve) -> None:
        server = serve({})
        with pytest.raises(MediaHttpStatusError):
            fetch(_secret_url(server.url(""), "/missing.png"))
        _assert_no_secret_logged(self.caplog.records)

    def test_connection_failure(self) -> None:
        with pytest.raises(MediaDownloadError):
            fetch(_secret_url(f"http://127.0.0.1:{unused_port()}", "/img.png"))
        assert any("download failed" in r.getMessage() for r in self.caplog.records)
        _assert_no_secret_logged(self.caplog.records)

    @pytest.mark.asyncio
    async def test_timeout(self, serve) -> None:
        server = serve({"/slow": trickle})
        slots = DownloadSlots()
        with pytest.raises(MediaDownloadTimeoutError):
            await download(_secret_url(server.url(""), "/slow"), slots, limits=limits(timeout_seconds=0.3))
        assert await wait_until(lambda: slots.in_flight == 0)
        assert any("abandoned" in r.getMessage() for r in self.caplog.records)
        _assert_no_secret_logged(self.caplog.records)

    def test_malformed_url(self) -> None:
        with pytest.raises(MediaUrlMalformedError):
            fetch(f"http://alice:{_USER_SECRET}@127.0.0.1\\@x.example/p?q={_QUERY_SECRET}")
        assert any("refused" in r.getMessage() for r in self.caplog.records)
        _assert_no_secret_logged(self.caplog.records)


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

class TestPresentation:
    def test_downloaded_media_repr_hides_the_bytes(self) -> None:
        assert repr(DownloadedMedia(b"secret-bytes")) == "DownloadedMedia(<12 bytes>)"

    @pytest.mark.parametrize(
        "max_bytes, text",
        [(50 * 1024 * 1024, "50 MB"), (512 * 1024, "512 KB"), (1536, "1.5 KB"), (1000, "1000 bytes")],
    )
    def test_size_in_messages(self, max_bytes: int, text: str) -> None:
        assert MediaDownloadTooLargeError(max_bytes, "u").message == (
            f"File is larger than the {text} download limit"
        )


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

class TestConfig:
    def test_defaults(self) -> None:
        lim = limits_from_config(Config())
        assert lim.max_bytes == 50 * 1024 * 1024
        assert lim.timeout_seconds == 20.0
        assert validate_media_download_limits(Config()) == []

    def test_default_timeout_stays_below_the_tunnel_response_timeout(self) -> None:
        from anki_mcp_server.tunnel.in_memory_transport import _RESPONSE_TIMEOUT

        assert Config().media_download_timeout_seconds < _RESPONSE_TIMEOUT

    def test_shipped_config_json_declares_the_defaults(self) -> None:
        shipped = json.loads((_ADDON_DIR / "config.json").read_text())
        assert shipped["media_max_download_mb"] == Config().media_max_download_mb
        assert shipped["media_download_timeout_seconds"] == Config().media_download_timeout_seconds

    def test_configured_values(self) -> None:
        config = Config.from_dict({"media_max_download_mb": 0.5, "media_download_timeout_seconds": 5})
        assert limits_from_config(config) == DownloadLimits(max_bytes=512 * 1024, timeout_seconds=5.0)

    @pytest.mark.parametrize("bad", [0, -1, True, "50", None, float("inf"), float("nan")])
    def test_invalid_values_fall_back_to_the_defaults_with_a_warning(self, bad: Any) -> None:
        config = Config.from_dict({"media_max_download_mb": bad, "media_download_timeout_seconds": bad})
        lim = limits_from_config(config)
        assert lim.max_bytes == 50 * 1024 * 1024
        assert lim.timeout_seconds == 20.0
        warnings = validate_media_download_limits(config)
        assert len(warnings) == 2
        assert warnings[0].startswith("media_max_download_mb:")
        assert warnings[1].startswith("media_download_timeout_seconds:")
