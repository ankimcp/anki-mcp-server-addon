"""Bounded URL downloads for media tools, run off the Qt main thread.

The bytes are fetched with Anki's own HTTP client (``anki.httpclient.HttpClient``,
a thin wrapper around a ``requests`` session). This module only adds the limits
around it:

- The URL that is validated is the URL that is sent. Every URL -- the initial
  one and each redirect target -- is first normalised exactly as requests
  prepares it (``PreparedRequest.prepare_url``: IDNA2008, percent-decoding of
  the host, backslash handling), and that prepared URL is both passed to the
  injected SSRF validator (``media_validators.validate_media_url`` in
  production) and handed to ``HttpClient.get``. requests picks the host to
  connect to with ``urllib.parse.urlparse(prepared_url).hostname``, the same
  parse the validator uses. As defence in depth, a URL containing whitespace
  or control characters, or a backslash or ``%`` in its authority (characters
  on which URL parsers are known to disagree), is refused before that as
  malformed (``MediaUrlMalformedError``), as is one requests cannot prepare.
- Redirects are followed here, one ``HttpClient.get`` per hop: a response hook
  on the client's session stops requests from following a redirect itself, so
  no hop is contacted unchecked and a redirect's body is never read.
- A size cap, checked against Content-Length up front and enforced while
  reading, so an unbounded body is never buffered.
- One wall-clock deadline per URL. The asyncio side stops waiting at the
  deadline and nothing is written. The worker stops by itself as well: each
  request gets a short socket timeout that never reaches past the deadline,
  and the deadline is checked after every ``read1()`` (at most one socket read
  for a plain body).
- When the asyncio side gives up (deadline or cancellation) it tears the
  download down: every socket the download opened is shut down, which wakes a
  worker blocked in a read even while a server trickles header or chunk-size
  bytes. What teardown cannot interrupt is a DNS lookup (the validator's, or
  the one inside connect) or a connect/TLS handshake already in progress; those
  end on their own (the OS resolver timeout, the socket timeout). Connect
  tries each address the host resolves to in turn, each bounded by the socket
  timeout, so a host with N unreachable addresses can hold its worker for N
  socket timeouts. Teardown relies on urllib3 internals; where they are not
  as expected it is skipped (one warning per process) and abandoned workers
  end at their socket timeout and deadline checks instead.
- At most ``MAX_CONCURRENT_DOWNLOADS`` workers exist at once, abandoned ones
  that have not exited yet included; a download beyond that is refused.
- Logs never carry a query string, fragment or credentials: URLs are logged
  as ``scheme://host[:port]/path`` and library exceptions by type only, since
  their text embeds the full URL.

Compressed responses are refused: requests asks for ``identity``, and the body
is read raw, so the size cap counts exactly the bytes that will be stored and a
compression bomb is never inflated.

Nothing here imports Anki, Qt or requests at module load; they are imported
when a download runs.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import io
import logging
import math
import re
import socket
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Protocol

from .config import Config
from .handler_wrappers import HandlerError
from .media_validators import MediaUrlSchemeError
from .tunnel.proxy import mask_url_credentials

logger = logging.getLogger(__name__)

_BYTES_PER_KB = 1024
_BYTES_PER_MB = 1024 * 1024
# Socket timeout per request (connect, and each read); capped by the deadline.
_READ_TIMEOUT_SECONDS = 10.0
# urllib.request's redirect limit, which the previous downloader used.
_MAX_REDIRECTS = 10
_CHUNK_SIZE = 64 * 1024
_REQUEST_HEADERS = {"Accept-Encoding": "identity"}
# Download workers allowed to exist at once, abandoned ones included.
MAX_CONCURRENT_DOWNLOADS = 4
# asyncio.wait_for raises asyncio.TimeoutError, a distinct class before 3.11
# and an alias of the builtin from 3.11 on.
_WAIT_TIMEOUT_ERRORS = (TimeoutError, asyncio.TimeoutError)

_SCHEME_PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.\-]*://")
_WHITESPACE_OR_CONTROL_RE = re.compile(r"[\x00-\x20\x7f]")
_AMBIGUOUS_AUTHORITY_CHARS = ("\\", "%")


class HttpClientLike(Protocol):
    """The part of ``anki.httpclient.HttpClient`` this module relies on."""

    session: Any
    timeout: float

    def get(self, url: str, headers: Optional[dict[str, str]] = None) -> Any: ...

    def close(self) -> None: ...


HttpClientFactory = Callable[[], HttpClientLike]
UrlValidator = Callable[[str], object]
Clock = Callable[[], float]


def anki_http_client() -> HttpClientLike:
    """Production client factory: a fresh Anki ``HttpClient`` per download."""
    from anki.httpclient import HttpClient

    return HttpClient()


@dataclass(frozen=True)
class DownloadLimits:
    max_bytes: int
    timeout_seconds: float
    read_timeout_seconds: float = _READ_TIMEOUT_SECONDS
    max_redirects: int = _MAX_REDIRECTS


@dataclass(frozen=True)
class DownloadedMedia:
    """A URL source that ``download_media`` has already fetched."""

    content: bytes = field(repr=False)

    def __repr__(self) -> str:
        return f"DownloadedMedia(<{len(self.content)} bytes>)"


def _format_size(num_bytes: float) -> str:
    for unit, size in (("MB", _BYTES_PER_MB), ("KB", _BYTES_PER_KB)):
        if num_bytes >= size:
            return f"{num_bytes / size:.1f}".rstrip("0").rstrip(".") + f" {unit}"
    return f"{int(num_bytes)} bytes"


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class MediaDownloadError(HandlerError):
    """A URL download failed after the URL itself passed validation."""


class MediaDownloadTooLargeError(MediaDownloadError):
    def __init__(self, max_bytes: int, url: str) -> None:
        super().__init__(
            f"File is larger than the {_format_size(max_bytes)} download limit",
            hint=(
                "Use a smaller file, or raise media_max_download_mb in the "
                "add-on config."
            ),
            code="limit_exceeded",
            url=url,
        )


class MediaDownloadTimeoutError(MediaDownloadError):
    def __init__(self, timeout_seconds: float, url: str) -> None:
        super().__init__(
            f"Download did not finish within {timeout_seconds:g} seconds",
            hint=(
                "Try again or use a faster source, or raise "
                "media_download_timeout_seconds in the add-on config."
            ),
            code="limit_exceeded",
            url=url,
        )


class MediaDownloadStalledError(MediaDownloadError):
    def __init__(self, read_timeout_seconds: float, url: str) -> None:
        super().__init__(
            f"Download timed out: the server sent nothing for "
            f"{read_timeout_seconds:g} seconds",
            hint="Try again later or use another source.",
            url=url,
        )


class MediaDownloadTruncatedError(MediaDownloadError):
    def __init__(self, url: str) -> None:
        super().__init__(
            "Download was cut short: the server closed the connection before "
            "sending the whole file",
            hint="Try again.",
            url=url,
        )


class MediaDownloadBusyError(MediaDownloadError):
    def __init__(self, limit: int, url: str) -> None:
        super().__init__(
            f"Too many URL downloads in progress (at most {limit})",
            hint="Retry once one of the running downloads has finished.",
            code="limit_exceeded",
            url=url,
        )


_MALFORMED_HINT = (
    "Pass a plain http(s) URL: no spaces, control characters or backslashes, "
    "no percent-encoding in the host, and an internationalized host name in "
    "its xn-- (punycode) form."
)


class MediaUrlMalformedError(HandlerError):
    """A URL refused for its syntax: parsers could read different hosts from it."""

    def __init__(self) -> None:
        super().__init__(
            "Malformed or ambiguous URL",
            hint=_MALFORMED_HINT,
            code="validation_error",
        )


class MediaRedirectMalformedError(MediaDownloadError):
    def __init__(self, url: str) -> None:
        super().__init__(
            "URL redirect target is malformed or ambiguous",
            hint="The server redirected to a URL that cannot be checked safely. " + _MALFORMED_HINT,
            code="validation_error",
            url=url,
        )


class MediaRedirectBlockedError(MediaDownloadError):
    def __init__(self, url: str) -> None:
        super().__init__(
            "URL redirect target is blocked",
            hint=(
                "The URL redirects to a restricted network address or a "
                "non-HTTP(S) URL. Use a publicly routable URL instead."
            ),
            code="validation_error",
            url=url,
        )


class MediaHttpStatusError(MediaDownloadError):
    def __init__(self, status: int, reason: str, url: str) -> None:
        super().__init__(
            f"HTTP error downloading file: {status} {reason}",
            url=url,
        )


# ---------------------------------------------------------------------------
# Concurrency cap and teardown
# ---------------------------------------------------------------------------

class DownloadSlots:
    """Counts download workers that have not exited yet, up to ``limit``.

    A slot is taken before a worker starts and given back only when the
    worker thread itself ends, so a download the asyncio side abandoned keeps
    its slot until it has really stopped.
    """

    def __init__(self, limit: int = MAX_CONCURRENT_DOWNLOADS) -> None:
        self._limit = limit
        self._lock = threading.Lock()
        self._in_flight = 0

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def in_flight(self) -> int:
        with self._lock:
            return self._in_flight

    def try_acquire(self) -> bool:
        with self._lock:
            if self._in_flight >= self._limit:
                return False
            self._in_flight += 1
            return True

    def release(self) -> None:
        with self._lock:
            self._in_flight -= 1


class _Teardown:
    """Lets the abandoning side stop a worker blocked in a socket read.

    The worker registers every socket its client connects; ``abort`` shuts
    them all down (a later connect is shut down as soon as it registers).
    ``socket.socket.shutdown`` is called unbound so an ``ssl.SSLSocket``'s
    own ``shutdown`` (which drops its SSL object first) is bypassed: only the
    file descriptor is shut down, and the blocked read fails at once.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._aborted = False
        self._sockets: list[Any] = []

    @property
    def aborted(self) -> bool:
        return self._aborted

    def register(self, sock: Any) -> None:
        with self._lock:
            if not self._aborted:
                self._sockets.append(sock)
                return
        _shutdown_socket(sock)

    def abort(self) -> None:
        with self._lock:
            self._aborted = True
            sockets, self._sockets = self._sockets, []
        for sock in sockets:
            _shutdown_socket(sock)


def _shutdown_socket(sock: Any) -> None:
    try:
        if isinstance(sock, socket.socket):
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        else:
            sock.shutdown(socket.SHUT_RDWR)
    except (OSError, AttributeError, ValueError):
        pass


class WarnOnce:
    """Logs ``message % detail`` at WARNING on the first call only."""

    def __init__(self, message: str) -> None:
        self._message = message
        self._lock = threading.Lock()
        self._done = False

    def __call__(self, detail: str) -> None:
        with self._lock:
            if self._done:
                return
            self._done = True
        logger.warning(self._message, detail)


# Process-wide: the internals do not change between downloads, so one warning
# says it all. Tests inject their own instance.
_TEARDOWN_UNAVAILABLE = WarnOnce(
    "Media download teardown unavailable (HTTP library internals differ: "
    "missing %s); abandoned downloads end at their socket timeout and "
    "deadline checks instead"
)


def _missing_pool_internals(manager: Any, label: str) -> list[str]:
    classes = getattr(manager, "pool_classes_by_scheme", None)
    if not isinstance(classes, dict):
        return [f"{label}.pool_classes_by_scheme"]
    missing = []
    for pool_cls in classes.values():
        conn_cls = getattr(pool_cls, "ConnectionCls", None)
        if not isinstance(conn_cls, type) or not callable(getattr(conn_cls, "connect", None)):
            missing.append(f"{getattr(pool_cls, '__name__', pool_cls)!s}.ConnectionCls.connect")
    return missing


def _track_connections(
    client: HttpClientLike,
    teardown: _Teardown,
    on_unavailable: Callable[[str], None],
) -> None:
    """Make every connection ``client`` opens register its socket with ``teardown``.

    Swaps in per-download subclasses of the urllib3 pool and connection
    classes this client's adapters already use (so Anki's own adapters, TLS
    setup and any proxy pool class stay as they are), on the adapters' pool
    managers and on proxy managers created later. Only this client instance
    is touched; urllib3's shared class table is never mutated.

    Teardown is best effort, not a security control: when the expected
    internals are not there, nothing is swapped, ``on_unavailable`` gets a
    description of what is missing, and the download goes on without it.
    """
    adapters = getattr(getattr(client, "session", None), "adapters", None)
    if not hasattr(adapters, "values"):
        on_unavailable("session.adapters")
        return
    unique = list({id(a): a for a in adapters.values()}.values())
    missing: list[str] = []
    for adapter in unique:
        name = type(adapter).__name__
        if not callable(getattr(adapter, "proxy_manager_for", None)):
            missing.append(f"{name}.proxy_manager_for")
        manager = getattr(adapter, "poolmanager", None)
        if manager is None:
            missing.append(f"{name}.poolmanager")
        else:
            missing.extend(_missing_pool_internals(manager, f"{name}.poolmanager"))
    if missing:
        on_unavailable(", ".join(dict.fromkeys(missing)))
        return

    def tracked_pool(pool_cls: type) -> type:
        conn_cls = pool_cls.ConnectionCls

        def connect(self: Any) -> None:
            conn_cls.connect(self)
            teardown.register(self.sock)

        tracked_conn = type(f"_Tracked{conn_cls.__name__}", (conn_cls,), {"connect": connect})
        return type(f"_Tracked{pool_cls.__name__}", (pool_cls,), {"ConnectionCls": tracked_conn})

    def install(manager: Any) -> Any:
        if getattr(manager, "_ankimcp_tracked", False):
            return manager
        missing_here = _missing_pool_internals(manager, type(manager).__name__)
        if missing_here:
            on_unavailable(", ".join(missing_here))
            return manager
        manager.pool_classes_by_scheme = {
            scheme: tracked_pool(cls)
            for scheme, cls in manager.pool_classes_by_scheme.items()
        }
        manager._ankimcp_tracked = True
        return manager

    for adapter in unique:
        install(adapter.poolmanager)
        proxy_manager_for = adapter.proxy_manager_for
        adapter.proxy_manager_for = (
            lambda proxy, _original=proxy_manager_for, **kwargs: install(_original(proxy, **kwargs))
        )


# ---------------------------------------------------------------------------
# URL preparation
# ---------------------------------------------------------------------------

def prepare_url(url: str) -> str:
    """Return ``url`` as requests will send it, or raise a HandlerError.

    The result is what must be validated and what must be sent: requests
    connects to ``urlparse(result).hostname`` and prepares an already
    prepared URL to itself (checked here; a URL for which that fails is
    refused). Pure: no I/O. A non-HTTP(S) scheme raises
    ``MediaUrlSchemeError``; a URL with characters parsers disagree on, or one
    requests cannot prepare, raises ``MediaUrlMalformedError``.
    """
    try:
        scheme = urllib.parse.urlsplit(url).scheme.lower()
    except ValueError:
        logger.warning("Media URL refused (unparseable): %s", _log_url(url))
        raise MediaUrlMalformedError() from None
    if scheme not in ("http", "https"):
        raise MediaUrlSchemeError(scheme or "<empty>")

    if _WHITESPACE_OR_CONTROL_RE.search(url) or not _SCHEME_PREFIX_RE.match(url):
        logger.warning("Media URL refused (ambiguous syntax): %s", _log_url(url))
        raise MediaUrlMalformedError()
    authority = re.split(r"[/?#]", url.split("://", 1)[1], maxsplit=1)[0]
    if any(char in authority for char in _AMBIGUOUS_AUTHORITY_CHARS):
        logger.warning("Media URL refused (ambiguous authority): %s", _log_url(url))
        raise MediaUrlMalformedError()

    from requests.models import PreparedRequest

    try:
        first = PreparedRequest()
        first.prepare_url(url, None)
        again = PreparedRequest()
        again.prepare_url(first.url, None)
    except Exception as exc:
        logger.warning(
            "Media URL refused (requests cannot prepare it, %s): %s",
            type(exc).__name__, _log_url(url),
        )
        raise MediaUrlMalformedError() from None
    if again.url != first.url:
        logger.warning("Media URL refused (unstable preparation): %s", _log_url(url))
        raise MediaUrlMalformedError()
    return first.url


def _log_url(url: str) -> str:
    """``scheme://host[:port]/path`` for the log: no credentials, query or
    fragment (pre-signed URLs carry their secret in the query)."""
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "<unparseable URL>"
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    return urllib.parse.urlunsplit((parts.scheme, netloc, parts.path, "", ""))[:300]


# ---------------------------------------------------------------------------
# Blocking download (worker thread)
# ---------------------------------------------------------------------------

class _Redirect(Exception):
    """Raised by the response hook to hand a redirect back to the hop loop."""

    def __init__(self, target: str) -> None:
        super().__init__(target)
        self.target = target


def _stop_at_redirect(session: Any) -> Callable[..., None]:
    """A requests ``response`` hook that refuses to let requests follow redirects.

    requests dispatches session hooks for every response inside
    ``Session.send``, before ``resolve_redirects`` would read the redirect's
    body and send the next request; raising here ends ``HttpClient.get`` with
    the absolute redirect target instead.
    """

    def hook(response: Any, *args: Any, **kwargs: Any) -> None:
        if not response.is_redirect:
            return None
        location = session.get_redirect_target(response)
        target, _fragment = urllib.parse.urldefrag(
            urllib.parse.urljoin(response.url, location)
        )
        response.close()
        raise _Redirect(target)

    return hook


class MediaDownloader:
    """Downloads one URL within ``DownloadLimits``. Blocking; never call it on
    the Qt main thread (``download_media`` runs it on its own thread).
    """

    def __init__(
        self,
        *,
        client_factory: HttpClientFactory,
        validate_url: UrlValidator,
        limits: DownloadLimits,
        clock: Clock = time.monotonic,
        on_teardown_unavailable: Callable[[str], None] = _TEARDOWN_UNAVAILABLE,
    ) -> None:
        self._client_factory = client_factory
        self._validate_url = validate_url
        self._limits = limits
        self._clock = clock
        self._on_teardown_unavailable = on_teardown_unavailable

    def fetch(self, url: str, deadline: float, teardown: Optional[_Teardown] = None) -> bytes:
        """Return the body of ``url`` (after redirects), or raise a HandlerError.

        ``deadline`` is a ``clock()`` value; the download fails once it passes
        or once ``teardown`` is aborted.
        """
        teardown = teardown or _Teardown()
        shown = mask_url_credentials(url)
        client = self._client_factory()
        try:
            _track_connections(client, teardown, self._on_teardown_unavailable)
            client.session.hooks.setdefault("response", []).append(
                _stop_at_redirect(client.session)
            )
            target = url
            for hop in range(self._limits.max_redirects + 1):
                prepared = self._check_target(target, hop, deadline, teardown, shown)
                try:
                    response = self._send(client, prepared, deadline, teardown, shown)
                except _Redirect as redirect:
                    target = redirect.target
                    continue
                try:
                    return self._read_body(response, deadline, teardown, shown)
                finally:
                    response.close()
            raise MediaDownloadError(
                f"Too many redirects (more than {self._limits.max_redirects})",
                hint="Use the final URL of the file directly.",
                url=shown,
            )
        finally:
            client.close()

    def _check_target(
        self, target: str, hop: int, deadline: float, teardown: _Teardown, shown: str
    ) -> str:
        self._remaining(deadline, teardown, shown)
        if hop == 0:
            prepared = prepare_url(target)
            self._validate_url(prepared)
            return prepared
        try:
            prepared = prepare_url(target)
            self._validate_url(prepared)
        except HandlerError as exc:
            logger.warning(
                "Media URL redirect refused: url=%s, redirect_target=%s, reason=%s",
                _log_url(shown),
                _log_url(target),
                exc.message,
            )
            if isinstance(exc, MediaUrlMalformedError):
                raise MediaRedirectMalformedError(shown) from exc
            raise MediaRedirectBlockedError(shown) from exc
        return prepared

    def _send(
        self, client: HttpClientLike, prepared: str, deadline: float, teardown: _Teardown, shown: str
    ) -> Any:
        # HttpClient.get reads self.timeout on every call, so setting it per
        # hop keeps both the connect and each socket read inside the deadline.
        client.timeout = min(
            self._limits.read_timeout_seconds, self._remaining(deadline, teardown, shown)
        )
        try:
            return client.get(prepared, headers=dict(_REQUEST_HEADERS))
        except (_Redirect, HandlerError):
            raise
        except Exception as exc:
            raise self._network_error(exc, deadline, teardown, shown) from exc

    def _read_body(self, response: Any, deadline: float, teardown: _Teardown, shown: str) -> bytes:
        # A teardown that shut the socket mid-headers can leave requests with a
        # response built from the partial headers; never use it.
        self._remaining(deadline, teardown, shown)
        status = response.status_code
        if not 200 <= status < 300:
            raise MediaHttpStatusError(status, response.reason or "", shown)

        headers = response.headers
        encoding = headers.get("Content-Encoding", "").strip().lower()
        if encoding not in ("", "identity"):
            raise MediaDownloadError(
                f"Server sent a compressed response (Content-Encoding: {encoding})",
                hint="Only uncompressed downloads are supported; use a direct link to the file.",
                url=shown,
            )

        max_bytes = self._limits.max_bytes
        declared = _declared_length(headers)
        if declared is not None and declared > max_bytes:
            logger.warning(
                "Media URL download refused: url=%s, content_length=%d, limit=%d",
                _log_url(shown), declared, max_bytes,
            )
            raise MediaDownloadTooLargeError(max_bytes, shown)

        read1 = getattr(response.raw, "read1", None)
        if read1 is None:
            raise MediaDownloadError(
                "This Anki's HTTP library cannot read a download in bounded steps",
                hint="Update Anki to download media from a URL, or pass the file as data or path.",
                url=shown,
            )

        # BytesIO.getvalue() hands back its own buffer without another copy,
        # so peak memory stays close to the cap.
        body = io.BytesIO()
        while True:
            self._remaining(deadline, teardown, shown)
            try:
                chunk = read1(_CHUNK_SIZE, decode_content=False)
            except Exception as exc:
                raise self._network_error(exc, deadline, teardown, shown) from exc
            if not chunk:
                break
            body.write(chunk)
            if body.tell() > max_bytes:
                logger.warning(
                    "Media URL download stopped at the size limit: url=%s, limit=%d",
                    _log_url(shown), max_bytes,
                )
                raise MediaDownloadTooLargeError(max_bytes, shown)
        self._remaining(deadline, teardown, shown)
        return body.getvalue()

    def _remaining(self, deadline: float, teardown: _Teardown, shown: str) -> float:
        if teardown.aborted:
            raise MediaDownloadError("Download was abandoned", url=shown)
        remaining = deadline - self._clock()
        if remaining <= 0:
            raise MediaDownloadTimeoutError(self._limits.timeout_seconds, shown)
        return remaining

    def _network_error(
        self, exc: Exception, deadline: float, teardown: _Teardown, shown: str
    ) -> MediaDownloadError:
        # Library error text embeds the full URL (and any proxy URL), so
        # neither the client nor the log gets it: type and description only.
        logger.warning(
            "Media URL download failed: url=%s, error=%s (%s)",
            _log_url(shown), type(exc).__name__, _describe_network_error(exc),
        )
        if teardown.aborted:
            return MediaDownloadError("Download was abandoned", url=shown)
        if _is_timeout(exc):
            if deadline - self._clock() < self._limits.read_timeout_seconds:
                return MediaDownloadTimeoutError(self._limits.timeout_seconds, shown)
            return MediaDownloadStalledError(self._limits.read_timeout_seconds, shown)
        if _is_truncation(exc):
            return MediaDownloadTruncatedError(shown)
        return MediaDownloadError(
            f"Failed to download file: {_describe_network_error(exc)}",
            hint="Check the URL and that the server is reachable.",
            url=shown,
        )


def _declared_length(headers: Any) -> Optional[int]:
    """Content-Length when it frames the body (not chunked, well-formed)."""
    if "chunked" in headers.get("Transfer-Encoding", "").lower():
        return None
    value = headers.get("Content-Length", "").strip()
    if value.isascii() and value.isdigit():
        return int(value)
    return None


def _is_timeout(exc: BaseException) -> bool:
    """Whether ``exc`` itself is a timeout.

    Only the exception's own type counts, never its cause chain: urllib3's
    ``NewConnectionError`` (a refused or failed connect, which requests wraps
    in a plain ``ConnectionError``) subclasses ``ConnectTimeoutError`` for
    backwards compatibility, so it is excluded explicitly.
    """
    from requests.exceptions import Timeout
    from urllib3.exceptions import NewConnectionError
    from urllib3.exceptions import TimeoutError as Urllib3TimeoutError

    if isinstance(exc, NewConnectionError):
        return False
    return isinstance(exc, (TimeoutError, Timeout, Urllib3TimeoutError))


def _is_truncation(exc: BaseException) -> bool:
    """Whether ``exc`` reports a body that ended early (urllib3 wraps the
    ``IncompleteRead`` -- its own or http.client's -- in ``ProtocolError``)."""
    from http.client import IncompleteRead
    from urllib3.exceptions import ProtocolError

    if isinstance(exc, IncompleteRead):
        return True
    return isinstance(exc, ProtocolError) and isinstance(exc.__cause__, IncompleteRead)


def _describe_network_error(exc: Exception) -> str:
    from requests import exceptions as req

    if isinstance(exc, req.ProxyError):
        return "the proxy refused or failed the connection"
    if isinstance(exc, req.SSLError):
        return "the secure (TLS) connection could not be established"
    if isinstance(exc, req.ConnectionError):
        return "could not connect to the server"
    return f"the connection failed ({type(exc).__name__})"


# ---------------------------------------------------------------------------
# Async entry point (asyncio side)
# ---------------------------------------------------------------------------

def _start_worker(
    func: Callable[[], bytes], on_exit: Callable[[], None]
) -> asyncio.Future[bytes]:
    """Run ``func`` on its own daemon thread; return a future for its result.

    A thread per download rather than a pool: an abandoned one finishes on
    its own without holding a slot other work needs (the bridge executor, or
    asyncio's default executor, which also serves DNS lookups), and a daemon
    thread never delays Anki's exit. ``on_exit`` runs when the thread ends.
    Cancelling the returned future abandons the result: ``asyncio.wrap_future``
    drops a result that arrives for a cancelled waiter.
    """
    future: concurrent.futures.Future[bytes] = concurrent.futures.Future()

    def run() -> None:
        try:
            if not future.set_running_or_notify_cancel():
                return
            try:
                result = func()
            except BaseException as exc:  # noqa: BLE001 - delivered to the awaiting side
                future.set_exception(exc)
            else:
                future.set_result(result)
        finally:
            on_exit()

    waiter = asyncio.wrap_future(future)
    threading.Thread(target=run, name="ankimcp-media-download", daemon=True).start()
    return waiter


async def download_media(
    url: str,
    *,
    limits: DownloadLimits,
    validate_url: UrlValidator,
    slots: DownloadSlots,
    client_factory: HttpClientFactory = anki_http_client,
    clock: Clock = time.monotonic,
) -> bytes:
    """Download ``url`` within ``limits`` without blocking the event loop.

    ``validate_url`` is called (on the worker thread, since it may resolve
    DNS) with the prepared form of the URL and of every redirect target before
    it is contacted, and must raise a HandlerError to refuse one. Returns the
    body; raises a HandlerError for every failure. Waiting stops at the
    deadline even if the worker is still blocked; the download is then torn
    down and its late result discarded. ``slots`` caps concurrent workers.
    """
    shown = mask_url_credentials(url)
    # Pure syntax check first, so a bad URL gets its own error even when every
    # slot is busy. The worker prepares it again (same result) per hop.
    prepare_url(url)
    if not slots.try_acquire():
        logger.warning("Media URL download refused: %d downloads in progress", slots.limit)
        raise MediaDownloadBusyError(slots.limit, shown)

    try:
        downloader = MediaDownloader(
            client_factory=client_factory,
            validate_url=validate_url,
            limits=limits,
            clock=clock,
        )
        teardown = _Teardown()
        deadline = clock() + limits.timeout_seconds
        waiter = _start_worker(
            lambda: downloader.fetch(url, deadline, teardown), on_exit=slots.release
        )
    except BaseException:
        # The worker never ran, so its on_exit never will.
        slots.release()
        raise

    try:
        return await asyncio.wait_for(waiter, timeout=max(0.0, deadline - clock()))
    except _WAIT_TIMEOUT_ERRORS:
        teardown.abort()
        logger.warning(
            "Media URL download abandoned at its %gs deadline: url=%s",
            limits.timeout_seconds, _log_url(shown),
        )
        raise MediaDownloadTimeoutError(limits.timeout_seconds, shown) from None
    except BaseException:
        teardown.abort()
        raise


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

_LIMIT_FIELDS = ("media_max_download_mb", "media_download_timeout_seconds")


def _positive_number(value: object) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value <= 0:
        return None
    return float(value)


def limits_from_config(config: Config) -> DownloadLimits:
    """Download limits from the add-on config; an invalid value uses its default."""
    defaults = Config()
    mb = _positive_number(config.media_max_download_mb) or defaults.media_max_download_mb
    seconds = (
        _positive_number(config.media_download_timeout_seconds)
        or defaults.media_download_timeout_seconds
    )
    return DownloadLimits(
        max_bytes=max(1, int(mb * _BYTES_PER_MB)),
        timeout_seconds=float(seconds),
    )


def validate_media_download_limits(config: Config) -> list[str]:
    """Startup warnings for download limits that are not positive numbers.

    Advisory only, like the other ``validate_*`` config checks: the value is
    never rewritten, ``limits_from_config`` just uses the default for it.
    """
    defaults = Config()
    warnings: list[str] = []
    for name in _LIMIT_FIELDS:
        value = getattr(config, name)
        if _positive_number(value) is None:
            warnings.append(
                f"{name}: {value!r} is not a positive number -- the default "
                f"{getattr(defaults, name)!r} is used instead"
            )
    return warnings
