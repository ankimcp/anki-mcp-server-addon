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
import http.client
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
import urllib3.poolmanager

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
    prepared_host,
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
    endless_continue,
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
        "host, sent",
        [
            ("faß.de", "xn--fa-hia.de"),
            ("nas-büro.local", "xn--nas-bro-r2a.local"),
            ("NAS-Büro.local.", "xn--nas-bro-r2a.local."),
            ("xn--nas-bro-r2a.local", "xn--nas-bro-r2a.local"),
            ("Example.COM", "example.com"),
        ],
    )
    def test_prepared_host_is_the_host_prepare_url_sends(self, host: str, sent: str) -> None:
        assert prepared_host(host) == sent
        assert urllib.parse.urlsplit(prepare_url(f"http://{host}/x.png")).hostname == sent

    @pytest.mark.parametrize(
        "host",
        [
            "☃.example", "nas-büro.local:8080", "alice@nas-büro.local", "nas-büro.local/x",
            "nas büro.local", "nas-b%C3%BCro.local", "[nas-büro.local]", "a..büro", "", None, 5,
        ],
        ids=[
            "invalid_idna", "port", "userinfo", "path", "space", "percent", "brackets",
            "empty_label", "empty", "none", "not_a_string",
        ],
    )
    def test_prepared_host_refuses_anything_but_a_bare_host(self, host: object) -> None:
        assert prepared_host(host) is None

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

    @pytest.mark.parametrize(
        "url, prepared",
        [
            ("https://example.com/%2e/x.png", "https://example.com/x.png"),
            ("https://example.com/a/%2E%2E/x.png", "https://example.com/x.png"),
            ("https://example.com/%2e%2e/%2e%2e/x.png", "https://example.com/x.png"),
        ],
        ids=["dot", "dot_dot", "above_root"],
    )
    def test_encoded_dot_segments_are_prepared_to_a_fixed_point(self, url: str, prepared: str) -> None:
        # requests decodes %2e only after urllib3 removed dot segments, so one
        # preparation is not yet stable; the path settles, the host never moves.
        assert prepare_url(url) == prepared
        assert prepare_url(prepared) == prepared

    def test_encoded_dot_segment_url_is_validated_and_sent_settled(self, serve) -> None:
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

        url = f"http://127.0.0.1:{server.port}/%2e/img.png"
        assert fetch(url, validate=recording, factory=recording_factory) == b"abc"
        assert validated == requested == [server.url("/img.png")]
        assert server.paths() == ["/img.png"]

    def test_redirect_to_an_encoded_dot_segment_is_followed_settled(self, serve) -> None:
        server = serve({"/r": redirect("/a/%2E%2E/img.png"), "/img.png": body(b"abc")})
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

        assert fetch(server.url("/r"), validate=recording, factory=recording_factory) == b"abc"
        assert validated == requested == [server.url("/r"), server.url("/img.png")]
        assert server.paths() == ["/r", "/img.png"]

    @staticmethod
    def _patch_prepare(monkeypatch, rewrite: Callable[[str, int], str]) -> None:
        """Make every PreparedRequest.prepare_url call pass its result through
        ``rewrite(url, call_number)`` (same signature on both requests lines)."""
        original = requests.models.PreparedRequest.prepare_url
        calls = {"n": 0}

        def patched(self: Any, url: Any, params: Any) -> None:
            original(self, url, params)
            calls["n"] += 1
            self.url = rewrite(self.url, calls["n"])

        monkeypatch.setattr(requests.models.PreparedRequest, "prepare_url", patched)

    def test_authority_that_moves_between_preparations_is_refused(self, monkeypatch) -> None:
        # From the second preparation on, the host changes: the settled form
        # is self-consistent, but it is not the authority the URL started with.
        self._patch_prepare(
            monkeypatch,
            lambda url, n: url.replace("good.example", "evil.example") if n >= 2 else url,
        )
        with pytest.raises(MediaUrlMalformedError):
            prepare_url("http://good.example/x.png")

    def test_url_that_never_settles_is_refused(self, monkeypatch) -> None:
        self._patch_prepare(monkeypatch, lambda url, n: f"{url}{n}")
        with pytest.raises(MediaUrlMalformedError):
            prepare_url("http://good.example/x.png")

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


def _interim_response_cap() -> Any:
    """``http.client``'s cap on 100 Continue responses (CPython 3.13.15+ and
    3.14.7+), or None where ``begin()`` reads any number of them."""
    cap = getattr(http.client, "_MAXINTERIMRESPONSES", None)
    return cap if isinstance(cap, int) and not isinstance(cap, bool) else None


_INTERIM_RESPONSE_CAP = _interim_response_cap()

_INTERNALS_CHANGED = (
    "the HTTP library internals the teardown hook relies on changed "
    "(see media_download._track_connections)"
)


class TestTeardownHookGuard:
    """Goes red when an Anki, requests or urllib3 release changes what the
    teardown hook (``media_download._track_connections``) hooks into.

    Production only logs one warning and downloads without teardown in that
    case, so these tests are what notices it. They use the client under test
    (the real ``anki.httpclient.HttpClient`` with
    ``ANKIMCP_TEST_ANKI_HTTPCLIENT=1``), never a stand-in adapter.
    """

    def test_hook_attaches_to_every_adapter_of_the_real_client(self) -> None:
        client = client_factory()
        try:
            adapters = dict(client.session.adapters)
            assert {"http://", "https://"} <= set(adapters), adapters
            stock = {
                prefix: dict(adapter.poolmanager.pool_classes_by_scheme)
                for prefix, adapter in adapters.items()
            }
            problems: list[str] = []
            media_download._track_connections(client, media_download._Teardown(), problems.append)
            assert problems == [], f"{_INTERNALS_CHANGED}: {problems}"

            for prefix, adapter in adapters.items():
                assert "proxy_manager_for" in vars(adapter), f"{_INTERNALS_CHANGED}: {prefix}"
                managers = {
                    "pool manager": adapter.poolmanager,
                    # The hook installed for proxy managers requests creates later.
                    "proxy manager": adapter.proxy_manager_for("http://proxy.invalid:3128"),
                }
                for label, manager in managers.items():
                    classes = manager.pool_classes_by_scheme
                    assert {"http", "https"} <= set(classes), f"{_INTERNALS_CHANGED}: {prefix} {label}"
                    for scheme, pool_cls in classes.items():
                        where = f"{prefix} {label} {scheme}: {pool_cls.__name__}"
                        assert pool_cls.__name__.startswith("_Tracked"), f"{_INTERNALS_CHANGED}: {where}"
                        assert pool_cls.ConnectionCls.__name__.startswith("_Tracked"), (
                            f"{_INTERNALS_CHANGED}: {where}"
                        )
                for scheme, pool_cls in adapter.poolmanager.pool_classes_by_scheme.items():
                    # A subclass of the class the adapter already used: its TLS
                    # setup and any custom pool class stay in effect.
                    assert issubclass(pool_cls, stock[prefix][scheme]), (
                        f"{_INTERNALS_CHANGED}: {prefix} {scheme}: {pool_cls.__name__}"
                    )
            assert problems == [], f"{_INTERNALS_CHANGED}: {problems}"
            assert not media_download._TEARDOWN_UNAVAILABLE._done, _INTERNALS_CHANGED
        finally:
            client.close()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "route", [header_trickle, endless_continue], ids=["header_trickle", "endless_100_continue"]
    )
    async def test_teardown_ends_a_worker_the_server_never_releases(self, serve, route) -> None:
        # Without a working hook neither worker ever ends on its own (data
        # keeps arriving, so no socket timeout fires); the server only stops
        # when the fixture shuts it down, which also frees a stuck worker if
        # this test fails. From CPython 3.13.15 and 3.14.7 on, http.client
        # itself raises after _MAXINTERIMRESPONSES (100) 100 Continue
        # responses, long before the deadline, so there the 100 Continue case
        # would fail whatever the hook does.
        if route is endless_continue and _INTERIM_RESPONSE_CAP is not None:
            pytest.skip(
                f"this Python's http.client gives up by itself after {_INTERIM_RESPONSE_CAP} "
                f"'100 Continue' responses (_MAXINTERIMRESPONSES), so this case cannot show "
                f"whether teardown works; the header_trickle case is the guard here"
            )
        server = serve({"/slow": route})
        slots = DownloadSlots()
        warned: list[str] = []
        # The deadline, not an early library error, must end the wait.
        with pytest.raises(MediaDownloadTimeoutError):
            await download(
                server.url("/slow"), slots,
                limits=limits(timeout_seconds=0.5), on_teardown_unavailable=warned.append,
            )
        assert warned == [], f"{_INTERNALS_CHANGED}: {warned}"
        assert await wait_until(lambda: slots.in_flight == 0), (
            f"abandoned worker still running while the server keeps sending: {_INTERNALS_CHANGED}"
        )
        assert not server.stop.is_set()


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
        warn = WarnOnce("teardown unavailable: %s")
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

    @pytest.mark.asyncio
    async def test_warning_is_injectable_on_the_async_path(self, serve, caplog) -> None:
        server = serve({"/img.png": body(b"abc")})
        warn = WarnOnce("async teardown unavailable: %s")
        with caplog.at_level(logging.WARNING, logger="anki_mcp_server.media_download"):
            for _ in range(2):
                assert await download(
                    server.url("/img.png"),
                    client_factory=opaque_client_factory,
                    on_teardown_unavailable=warn,
                ) == b"abc"
        messages = [r.getMessage() for r in caplog.records]
        assert sum("async teardown unavailable" in m for m in messages) == 1
        # The process-wide instance was not used.
        assert not any(m.startswith("Media download teardown unavailable") for m in messages)

    def test_partial_swap_is_undone_and_the_download_continues(self, serve, caplog) -> None:
        # "https://" sorts first in session.adapters, so its swap succeeds
        # before the "http://" adapter refuses the proxy hook: everything
        # already swapped must be put back.
        server = serve({"/img.png": body(b"abc")})
        # fetch() closes the client when it is done, and HttpClient.close()
        # (and the stand-in's) sets client.session to None, so the adapters
        # and their stock pool-class tables are captured up front.
        adapters: dict[str, Any] = {}
        stock: dict[str, dict[Any, type]] = {}

        def factory() -> Any:
            client = client_factory()
            client.session.mount("https://", requests.adapters.HTTPAdapter())
            client.session.mount("http://", _NoProxyHookAdapter())
            adapters.update(client.session.adapters)
            for prefix, adapter in adapters.items():
                stock[prefix] = dict(adapter.poolmanager.pool_classes_by_scheme)
            return client

        warn = WarnOnce("partial teardown unavailable: %s")
        downloader = MediaDownloader(
            client_factory=factory,
            validate_url=ALLOW_LOOPBACK,
            limits=limits(),
            on_teardown_unavailable=warn,
        )
        with caplog.at_level(logging.WARNING, logger="anki_mcp_server.media_download"):
            assert downloader.fetch(server.url("/img.png"), time.monotonic() + 5.0) == b"abc"

        assert list(adapters) == ["https://", "http://"]
        for prefix, adapter in adapters.items():
            assert "proxy_manager_for" not in vars(adapter), prefix
            assert adapter.poolmanager.pool_classes_by_scheme == stock[prefix], prefix
            assert not any(
                cls.__name__.startswith("_Tracked")
                for cls in adapter.poolmanager.pool_classes_by_scheme.values()
            ), prefix
        assert [r.getMessage() for r in caplog.records if "partial teardown" in r.getMessage()] == [
            "partial teardown unavailable: could not hook _NoProxyHookAdapter "
            "pool or proxy classes: AttributeError"
        ]

    def test_later_proxy_manager_failure_leaves_direct_tracking_in_place(self, serve, caplog) -> None:
        server = serve({"/img.png": body(b"abc")})
        adapters: list[Any] = []

        def factory() -> Any:
            client = client_factory()
            adapter = _FrozenProxyManagerAdapter()
            client.session.mount("http://", adapter)
            adapters.append(adapter)
            return client

        warn = WarnOnce("proxy teardown unavailable: %s")
        downloader = MediaDownloader(
            client_factory=factory,
            validate_url=ALLOW_LOOPBACK,
            limits=limits(),
            on_teardown_unavailable=warn,
        )
        with caplog.at_level(logging.WARNING, logger="anki_mcp_server.media_download"):
            assert downloader.fetch(server.url("/img.png"), time.monotonic() + 5.0) == b"abc"
            (adapter,) = adapters
            # The hook installed for proxy managers requests creates later.
            manager = adapter.proxy_manager_for("http://proxy.invalid:3128")

        assert isinstance(manager, _FrozenProxyManager)
        assert manager.pool_classes_by_scheme == _FrozenProxyManager.STOCK
        assert all(
            cls.__name__.startswith("_Tracked")
            for cls in adapter.poolmanager.pool_classes_by_scheme.values()
        )
        assert [r.getMessage() for r in caplog.records if "proxy teardown" in r.getMessage()] == [
            "proxy teardown unavailable: could not track _FrozenProxyManager pool classes: AttributeError"
        ]


class TestAttributeSwaps:
    def test_undo_restores_a_slot_instead_of_deleting_it(self) -> None:
        class Slotted:
            __slots__ = ("pool_classes_by_scheme",)

        target = Slotted()
        target.pool_classes_by_scheme = {"http": "stock"}
        swaps = media_download._AttributeSwaps()
        swaps.set(target, "pool_classes_by_scheme", {"http": "tracked"})
        swaps.undo()
        assert target.pool_classes_by_scheme == {"http": "stock"}

    def test_undo_removes_an_attribute_that_was_only_on_the_class(self) -> None:
        class Plain:
            def hook(self) -> str:
                return "class"

        target = Plain()
        swaps = media_download._AttributeSwaps()
        swaps.set(target, "hook", lambda: "instance")
        swaps.undo()
        assert "hook" not in vars(target)
        assert target.hook() == "class"


class _NoProxyHookAdapter(requests.adapters.HTTPAdapter):
    """Passes attribute detection but refuses the proxy-hook assignment."""

    def __setattr__(self, name: str, value: Any) -> None:
        if name == "proxy_manager_for":
            raise AttributeError("read-only")
        super().__setattr__(name, value)


class _FrozenProxyManager:
    """A proxy manager stand-in whose pool-class table cannot be replaced."""

    STOCK = dict(urllib3.poolmanager.pool_classes_by_scheme)

    def __init__(self) -> None:
        object.__setattr__(self, "pool_classes_by_scheme", dict(self.STOCK))

    def __setattr__(self, name: str, value: Any) -> None:
        raise AttributeError("frozen")


class _FrozenProxyManagerAdapter(requests.adapters.HTTPAdapter):
    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> Any:
        return _FrozenProxyManager()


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

    def test_unresolvable_location_is_a_malformed_redirect(self, serve) -> None:
        # urljoin raises ValueError ("Invalid IPv6 URL") for "//[" inside the
        # response hook; that must not surface as a connection failure.
        server = serve({"/r": redirect("//[")})
        with pytest.raises(MediaRedirectMalformedError) as excinfo:
            fetch(server.url("/r"))
        assert excinfo.value.__context__ is None
        assert server.paths() == ["/r"]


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

    def test_server_reason_phrase_is_cut_and_escaped(self, serve) -> None:
        def long_reason(h: Any, _srv: Any) -> None:
            h.send_response(404, "Bad\x07" + "R" * 500)
            h.send_header("Content-Length", "0")
            h.end_headers()

        server = serve({"/img.png": long_reason})
        with pytest.raises(MediaHttpStatusError) as excinfo:
            fetch(server.url("/img.png"))
        message = excinfo.value.message
        assert message.startswith("HTTP error downloading file: 404 Bad\\x07RRR"), message
        assert len(message) < 150, len(message)
        assert message.isprintable(), repr(message)

    def test_server_content_encoding_is_cut_and_escaped(self, serve) -> None:
        encoding = "gzip\x07" + "y" * 500
        server = serve({"/img.png": body(b"\x1f\x8b", headers={"Content-Encoding": encoding})})
        with pytest.raises(MediaDownloadError) as excinfo:
            fetch(server.url("/img.png"))
        message = excinfo.value.message
        assert "Content-Encoding: gzip\\x07yyy" in message, message
        assert len(message) < 200, len(message)
        assert message.isprintable(), repr(message)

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
# NEL (C1 control), LINE SEPARATOR, RIGHT-TO-LEFT OVERRIDE -- built with chr()
# so no invisible character sits in this source file.
_NON_PRINTABLE_CHARS = [chr(0x85), chr(0x2028), chr(0x202E)]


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


def _assert_chain_is_clean(error: BaseException) -> None:
    """No exception linked from ``error`` (cause or context) carries a secret.

    The raised error's own ``data`` keeps the client's URL by design; only the
    linked exceptions, which a ``logger.exception`` would print, are checked.
    """
    seen: set[int] = set()
    linked = [error.__cause__, error.__context__]
    while linked:
        current = linked.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        text = f"{current!s} {current!r}"
        assert _QUERY_SECRET not in text, text
        assert _USER_SECRET not in text, text
        linked.extend([current.__cause__, current.__context__])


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
        with pytest.raises(MediaDownloadError) as excinfo:
            fetch(_secret_url(f"http://127.0.0.1:{unused_port()}", "/img.png"))
        assert any("download failed" in r.getMessage() for r in self.caplog.records)
        _assert_no_secret_logged(self.caplog.records)
        # requests' own exception text holds the full URL: it must not ride along.
        assert excinfo.value.__cause__ is None
        assert excinfo.value.__context__ is None
        _assert_chain_is_clean(excinfo.value)

    def test_truncated_body_error_chain(self, serve) -> None:
        server = serve({"/img.png": truncated})
        with pytest.raises(MediaDownloadTruncatedError) as excinfo:
            fetch(_secret_url(server.url(""), "/img.png"))
        assert excinfo.value.__cause__ is None
        assert excinfo.value.__context__ is None
        _assert_no_secret_logged(self.caplog.records)

    @pytest.mark.parametrize(
        "url",
        [
            f"http:alice:{_USER_SECRET}@example.com/x.png",
            f"http:/alice:{_USER_SECRET}@example.com/x.png?q={_QUERY_SECRET}",
        ],
        ids=["no_slashes", "one_slash"],
    )
    def test_url_without_double_slash(self, url: str) -> None:
        with pytest.raises(MediaUrlMalformedError):
            fetch(url)
        refused = [r.getMessage() for r in self.caplog.records if "refused" in r.getMessage()]
        assert refused and all("example.com" not in m for m in refused), refused
        _assert_no_secret_logged(self.caplog.records)

    def test_backslash_authority_names_no_host(self) -> None:
        with pytest.raises(MediaUrlMalformedError):
            fetch(f"http://127.0.0.1\\@decoy.example/x.png?q={_QUERY_SECRET}")
        refused = [r.getMessage() for r in self.caplog.records if "refused" in r.getMessage()]
        assert refused, self.caplog.records
        for message in refused:
            assert "decoy.example" not in message
            assert "127.0.0.1" not in message
            assert "ambiguous authority" in message
        _assert_no_secret_logged(self.caplog.records)

    def test_control_characters_in_a_redirect_target_are_escaped(self, serve) -> None:
        server = serve({})
        server.routes["/r"] = redirect(f"/a\x01b.png?token={_QUERY_SECRET}")
        with pytest.raises(MediaRedirectMalformedError):
            fetch(_secret_url(server.url(""), "/r"))
        messages = [r.getMessage() for r in self.caplog.records if r.name.startswith("anki_mcp_server")]
        assert any("redirect refused" in m for m in messages)
        assert not any("\x01" in m for m in messages)
        assert any("\\x01" in m for m in messages)
        _assert_no_secret_logged(self.caplog.records)

    def test_unparseable_netloc_does_not_chain_its_text(self) -> None:
        # urlsplit's ValueError quotes the whole netloc, password included
        # ("... contains invalid characters under NFKC normalization").
        url = f"http://alice:{_USER_SECRET}@a＃b.example/x.png?q={_QUERY_SECRET}"
        with pytest.raises(MediaUrlMalformedError) as excinfo:
            fetch(url)
        assert excinfo.value.__cause__ is None
        assert excinfo.value.__context__ is None
        _assert_chain_is_clean(excinfo.value)
        _assert_no_secret_logged(self.caplog.records)

    @pytest.mark.parametrize(
        "char", _NON_PRINTABLE_CHARS, ids=["nel", "line_separator", "bidi_override"]
    )
    def test_non_printable_characters_in_a_prepared_path_are_percent_encoded(self, char: str) -> None:
        # Once prepared, the URL is logged as sent: requests percent-encodes
        # the character, so the line carries that form and never the raw one.
        url = f"http://127.0.0.1:{unused_port()}/a{char}b.png?q={_QUERY_SECRET}"
        with pytest.raises(MediaDownloadError):
            fetch(url)
        messages = [r.getMessage() for r in self.caplog.records if r.name.startswith("anki_mcp_server")]
        failed = [m for m in messages if "download failed" in m]
        assert failed, messages
        assert not any(char in m for m in messages), messages
        encoded = urllib.parse.quote(char)
        assert all(f"/a{encoded}b.png" in m for m in failed), failed
        _assert_no_secret_logged(self.caplog.records)

    @pytest.mark.parametrize(
        "char", _NON_PRINTABLE_CHARS, ids=["nel", "line_separator", "bidi_override"]
    )
    def test_non_printable_characters_in_an_unprepared_path_are_escaped(self, char: str) -> None:
        # The C0 control gets the URL refused before preparation, so the
        # refusal line shows the client's own path, escaped.
        url = f"http://127.0.0.1:{unused_port()}/a\x01{char}b.png?q={_QUERY_SECRET}"
        with pytest.raises(MediaUrlMalformedError):
            fetch(url)
        messages = [r.getMessage() for r in self.caplog.records if r.name.startswith("anki_mcp_server")]
        refused = [m for m in messages if "refused" in m]
        assert refused, messages
        assert not any(char in m or "\x01" in m for m in messages), messages
        escaped = "\\x01" + char.encode("unicode_escape").decode("ascii")
        assert any(f"/a{escaped}b.png" in m for m in refused), refused
        _assert_no_secret_logged(self.caplog.records)

    @pytest.mark.parametrize(
        "char", _NON_PRINTABLE_CHARS, ids=["nel", "line_separator", "bidi_override"]
    )
    def test_non_printable_characters_in_the_host_give_a_placeholder(self, char: str) -> None:
        with pytest.raises(MediaUrlMalformedError):
            fetch(f"http://alice:{_USER_SECRET}@h{char}x.example/x.png")
        messages = [r.getMessage() for r in self.caplog.records if r.name.startswith("anki_mcp_server")]
        refused = [m for m in messages if "refused" in m]
        assert refused, messages
        assert not any(char in m for m in messages), messages
        assert all("x.example" not in m for m in refused), refused
        assert any("ambiguous authority" in m for m in refused), refused
        _assert_no_secret_logged(self.caplog.records)

    def test_non_http_redirect_target_names_no_host(self, serve) -> None:
        server = serve({"/r": redirect("sekret://good.example/x.png")})
        with pytest.raises(MediaRedirectBlockedError):
            fetch(_secret_url(server.url(""), "/r"))
        refused = [r.getMessage() for r in self.caplog.records if "redirect refused" in r.getMessage()]
        assert refused, self.caplog.records
        assert all("good.example" not in m and "sekret" not in m for m in refused), refused
        assert any("<non-http URL>" in m for m in refused), refused
        _assert_no_secret_logged(self.caplog.records)

    def test_long_non_http_redirect_scheme_keeps_the_line_bounded(self, serve) -> None:
        long_scheme = "a" * 5000
        server = serve({"/r": redirect(f"{long_scheme}://good.example/x.png")})
        with pytest.raises(MediaRedirectBlockedError) as excinfo:
            fetch(_secret_url(server.url(""), "/r"))
        refused = [r.getMessage() for r in self.caplog.records if "redirect refused" in r.getMessage()]
        assert refused, self.caplog.records
        for message in refused:
            assert len(message) < 400, len(message)
            assert "aaaaaaaaaa" not in message
        # What the client sees: fixed text, and only its own URL as context.
        error = excinfo.value
        assert error.message == "URL redirect target is blocked"
        assert "aaaaaaaaaa" not in (error.hint or "")
        assert list(error.data) == ["url"]
        assert "aaaaaaaaaa" not in error.data["url"]
        assert _USER_SECRET not in error.data["url"]

    def test_user_name_is_never_quoted_as_a_scheme(self) -> None:
        # Without "//", the part before the first colon parses as the scheme.
        with pytest.raises(MediaUrlSchemeError) as excinfo:
            prepare_url(f"alice:{_USER_SECRET}@good.example/x.png")
        assert "alice" not in excinfo.value.message
        assert excinfo.value.message == "URL is not an http(s) URL"

    @pytest.mark.parametrize(
        "url",
        ["javascript:alert(1)", "data:image/png;base64,iVBORw0KGgo=", "mailto:x@y.example", "example.com/x.png"],
        ids=["javascript", "data", "mailto", "no_scheme"],
    )
    def test_scheme_without_double_slash_is_described_not_quoted(self, url: str) -> None:
        with pytest.raises(MediaUrlSchemeError) as excinfo:
            prepare_url(url)
        assert excinfo.value.message == "URL is not an http(s) URL"
        assert excinfo.value.hint == "Only http and https URLs are supported."
        assert excinfo.value.code == "validation_error"

    def test_scheme_written_with_double_slash_keeps_its_message(self) -> None:
        with pytest.raises(MediaUrlSchemeError) as excinfo:
            prepare_url("ftp://example.com/x.png")
        assert excinfo.value.message == "URL scheme 'ftp' is not allowed"

    @staticmethod
    def _leaky_refusal(url: str) -> None:
        """A validator that refuses while handling an error quoting the URL,
        as validate_media_url does for parse and DNS failures."""
        try:
            raise ValueError(f"cannot resolve {url} ({_USER_SECRET})")
        except ValueError:
            raise MediaUrlBlockedError()

    def test_validator_refusal_chain_is_cut_on_the_first_hop(self, serve) -> None:
        server = serve({"/img.png": body(b"abc")})
        with pytest.raises(MediaUrlBlockedError) as excinfo:
            fetch(_secret_url(server.url(""), "/img.png"), validate=self._leaky_refusal)
        assert excinfo.value.__cause__ is None
        assert excinfo.value.__context__ is None
        _assert_chain_is_clean(excinfo.value)
        assert server.requests == []

    def test_refused_redirect_error_reaches_no_secret(self, serve) -> None:
        """End result for a redirect hop: nothing secret is reachable from the
        refused redirect's error (it is a new error raised outside the
        handler, so this holds with or without the refusal's chain cut)."""
        server = serve({"/r": redirect(f"/next.png?token={_QUERY_SECRET}")})
        first = prepare_url(_secret_url(server.url(""), "/r"))

        def validate(url: str) -> None:
            if url != first:
                self._leaky_refusal(url)

        with pytest.raises(MediaRedirectBlockedError) as excinfo:
            fetch(_secret_url(server.url(""), "/r"), validate=validate)
        assert excinfo.value.__context__ is None
        _assert_chain_is_clean(excinfo.value)
        assert server.paths() == [f"/r?X-Amz-Signature={_QUERY_SECRET}"]
        _assert_no_secret_logged(self.caplog.records)

    def test_refused_redirect_target_is_logged_as_prepared(self, serve) -> None:
        raw_host = "рaypal.com"
        server = serve({"/r": redirect(f"http://{raw_host}/x.png")})
        first = server.url("/r")

        def validate(url: str) -> None:
            if url != first:
                raise MediaUrlBlockedError()

        with pytest.raises(MediaRedirectBlockedError):
            fetch(first, validate=validate)
        refused = [r.getMessage() for r in self.caplog.records if "redirect refused" in r.getMessage()]
        assert refused and all("redirect_target=http://xn--aypal-uye.com/x.png" in m for m in refused), refused
        messages = [r.getMessage() for r in self.caplog.records if r.name.startswith("anki_mcp_server")]
        assert not any(raw_host in m for m in messages), messages

    @pytest.mark.parametrize(
        "host",
        ["a" * 64 + ".example", "a..example"],
        ids=["label_over_63", "empty_label"],
    )
    def test_host_label_getaddrinfo_cannot_encode_is_malformed(self, host: str) -> None:
        # requests prepares these, but the IDNA codec getaddrinfo uses raises
        # UnicodeError: the real validator must never see them.
        with pytest.raises(MediaUrlMalformedError) as excinfo:
            fetch(f"http://{host}/x.png", validate=validate_media_url)
        assert excinfo.value.__context__ is None

    @pytest.mark.parametrize(
        "host",
        ["a" * 64 + ".example", "a..example"],
        ids=["label_over_63", "empty_label"],
    )
    def test_redirect_to_a_host_label_getaddrinfo_cannot_encode_is_malformed(self, serve, host: str) -> None:
        server = serve({"/r": redirect(f"http://{host}/x.png")})
        with pytest.raises(MediaRedirectMalformedError) as excinfo:
            fetch(server.url("/r"))
        assert excinfo.value.__context__ is None
        assert server.paths() == ["/r"]

    def test_trailing_dot_and_63_character_labels_are_accepted(self) -> None:
        host = "a" * 63 + ".example."
        assert prepare_url(f"http://{host}/x.png") == f"http://{host}/x.png"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw_host",
        ["faß.de", "рaypal.com", "İx.example"],
        ids=["sharp_s", "cyrillic_er", "dotted_capital_i"],
    )
    async def test_logged_host_is_the_host_that_is_sent(self, raw_host: str) -> None:
        # A validator stuck past the deadline stands in for DNS, so nothing is
        # resolved; the deadline line logs the URL.
        url = f"http://{raw_host}/x.png"
        sent_host = urllib.parse.urlsplit(prepare_url(url)).hostname
        assert sent_host.startswith("xn--")
        if raw_host == "faß.de":
            assert sent_host == "xn--fa-hia.de"
        if raw_host == "рaypal.com":
            assert sent_host == "xn--aypal-uye.com"

        release = threading.Event()
        slots = DownloadSlots()
        try:
            with pytest.raises(MediaDownloadTimeoutError):
                await download(
                    url, slots,
                    limits=limits(timeout_seconds=0.2),
                    validate_url=lambda _url: release.wait(GENEROUS_BOUND),
                )
        finally:
            release.set()
        assert await wait_until(lambda: slots.in_flight == 0)

        messages = [r.getMessage() for r in self.caplog.records if r.name.startswith("anki_mcp_server")]
        abandoned = [m for m in messages if "abandoned" in m]
        assert abandoned and all(f"http://{sent_host}/x.png" in m for m in abandoned), abandoned
        assert not any(raw_host in m for m in messages), messages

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
