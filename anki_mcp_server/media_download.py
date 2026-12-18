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
  bytes, or keeps sending interim ``100 Continue`` responses. What teardown
  cannot interrupt is a DNS lookup (the validator's, or the one inside
  connect) or a connect/TLS handshake already in progress; those end on their
  own (the OS resolver timeout, the socket timeout). Connect tries each
  address the host resolves to in turn, each bounded by the socket timeout,
  so a host with N unreachable addresses can hold its worker for N socket
  timeouts. Teardown relies on urllib3 internals; where they are not as
  expected it is skipped (one warning per process, see below).
- Without teardown (only after that warning), a worker abandoned while the
  server is still sending its response headers (or, for a chunked body, a
  chunk-size line or the trailer lines after the last chunk) has no upper
  bound on its lifetime: the socket timeout only fires when no data arrives,
  and http.client before CPython 3.13.15 and 3.14.7 (Anki 25.09.5 ships
  3.13.5) reads any number of ``100 Continue`` responses and trailer lines;
  from those releases on it stops after 100 of each. A server that trickles
  those bytes, or (on an earlier Python) keeps sending ``100 Continue``
  responses or trailer lines, holds the worker and its slot until the server
  stops or Anki restarts; in the 100 Continue case the worker keeps
  receiving at full speed, using bandwidth and some CPU. Memory stays bounded
  (http.client discards what it skips), the client has already had its
  timeout error, and nothing is written. Other abandoned workers end at their
  next deadline check or socket timeout.
- At most ``MAX_CONCURRENT_DOWNLOADS`` workers exist at once, abandoned ones
  that have not exited yet included; a download beyond that is refused. While
  all of them are held, every further URL download is refused as busy until
  one ends (or Anki restarts); ``data``/``path`` sources and other tools are
  unaffected.
- Logs never carry a query string, fragment or credentials: http(s) URLs are
  logged as ``scheme://host[:port]/path`` with every non-printable character
  escaped; a non-http(s) URL, or one whose authority cannot be read
  unambiguously, as a placeholder naming no host. Library exceptions are
  logged by type only, since their text embeds the full URL, and no raised
  error keeps one (or anything else holding URL text) as its cause or
  context.
- Teardown setup that cannot complete (missing internals, a class that cannot
  be subclassed, an object that refuses the assignment) gets the same
  one-time warning. At download start every swap made so far is undone and
  that download runs without teardown. For a proxy manager requests creates
  later, only that manager is left untracked: connections through it are not
  torn down, while direct connections stay tracked.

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
from .media_validators import MediaUrlBlockedError, MediaUrlSchemeError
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


class MediaUrlNotHttpError(MediaUrlSchemeError):
    """A scheme error whose scheme is not quoted (see ``_scheme_error``)."""

    def __init__(self) -> None:
        HandlerError.__init__(
            self,
            "URL is not an http(s) URL",
            hint="Only http and https URLs are supported.",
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
    "Media download teardown unavailable (HTTP library internals differ: %s); "
    "abandoned downloads are not interrupted: they end at their next deadline "
    "check or socket timeout, or when the server stops sending"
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

    Teardown is best effort, not a security control. When the expected
    internals are not there, or a swap at download start fails, nothing stays
    swapped and the download goes on without teardown. When the swap fails
    for a proxy manager requests creates later, only that manager stays
    untracked. Either way ``on_unavailable`` gets a description of the
    problem.
    """
    adapters = getattr(getattr(client, "session", None), "adapters", None)
    if not hasattr(adapters, "values"):
        on_unavailable("missing session.adapters")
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
        on_unavailable("missing " + ", ".join(dict.fromkeys(missing)))
        return

    def tracked_pool(pool_cls: type) -> type:
        conn_cls = pool_cls.ConnectionCls

        def connect(self: Any) -> None:
            conn_cls.connect(self)
            sock = getattr(self, "sock", None)
            if sock is not None:
                teardown.register(sock)

        tracked_conn = type(f"_Tracked{conn_cls.__name__}", (conn_cls,), {"connect": connect})
        return type(f"_Tracked{pool_cls.__name__}", (pool_cls,), {"ConnectionCls": tracked_conn})

    def tracked_classes(manager: Any) -> dict[Any, type]:
        return {
            scheme: tracked_pool(cls)
            for scheme, cls in manager.pool_classes_by_scheme.items()
        }

    tracked_managers: set[int] = set()

    def install(manager: Any) -> Any:
        """Track a proxy manager requests creates later; never fails the request."""
        if id(manager) in tracked_managers:
            return manager
        missing_here = _missing_pool_internals(manager, type(manager).__name__)
        if missing_here:
            on_unavailable("missing " + ", ".join(missing_here))
            return manager
        swaps = _AttributeSwaps()
        try:
            swaps.set(manager, "pool_classes_by_scheme", tracked_classes(manager))
        except _SWAP_ERRORS as exc:
            swaps.undo()
            on_unavailable(
                f"could not track {type(manager).__name__} pool classes: {type(exc).__name__}"
            )
            return manager
        tracked_managers.add(id(manager))
        return manager

    swaps = _AttributeSwaps()
    try:
        for adapter in unique:
            manager = adapter.poolmanager
            swaps.set(manager, "pool_classes_by_scheme", tracked_classes(manager))
            proxy_manager_for = adapter.proxy_manager_for
            swaps.set(
                adapter,
                "proxy_manager_for",
                lambda proxy, _original=proxy_manager_for, **kwargs: install(_original(proxy, **kwargs)),
            )
            tracked_managers.add(id(manager))
    except _SWAP_ERRORS as exc:
        # Leave the client exactly as it was: stock classes, no teardown.
        swaps.undo()
        on_unavailable(
            f"could not hook {type(adapter).__name__} pool or proxy classes: {type(exc).__name__}"
        )


# Subclassing a class urllib3 or Anki made final, or assigning to an object
# that refuses new attributes.
_SWAP_ERRORS = (TypeError, AttributeError)


class _Swappable(Protocol):
    """A requests adapter or urllib3 pool manager whose public attributes are swapped.

    Declared so the private Anki API canary knows ``obj`` below is not an Anki
    object and does not check the names set on it (Anki 26.x's adapter is an
    Anki subclass of requests' one, but only requests' attributes are set).
    """


class _AttributeSwaps:
    """Attribute assignments that can be undone as a whole."""

    def __init__(self) -> None:
        self._undo: list[Callable[[], None]] = []

    def set(self, obj: _Swappable, name: str, value: Any) -> None:
        # Without an instance __dict__ (slots) the value lives in a slot:
        # undo must put the old value back, not delete the slot.
        instance_dict = getattr(obj, "__dict__", None)
        had_own = instance_dict is None or name in instance_dict
        old = getattr(obj, name, None)
        setattr(obj, name, value)

        # A closure keeps ``obj`` typed for the private Anki API canary; read
        # back out of a tuple it would be an unknown, possibly Anki, object.
        def restore() -> None:
            if had_own:
                setattr(obj, name, old)
            else:
                delattr(obj, name)

        self._undo.append(restore)

    def undo(self) -> None:
        for restore in reversed(self._undo):
            try:
                restore()
            except _SWAP_ERRORS:
                pass
        self._undo.clear()


# ---------------------------------------------------------------------------
# URL preparation
# ---------------------------------------------------------------------------

def prepare_url(url: str) -> str:
    """Return ``url`` as requests will send it, or raise a HandlerError.

    The result is what must be validated and what must be sent: requests
    connects to ``urlparse(result).hostname``, and the result must prepare to
    itself. The URL is prepared three times. The second preparation is the
    settled form, because one preparation is not always stable: requests
    decodes ``%2e`` to ``.`` after urllib3 has already removed dot segments,
    so ``/%2e/x`` becomes ``/./x`` and only then ``/x``. The third must equal
    the second, and the settled form must keep the first one's scheme and
    authority; otherwise the URL is refused. A settled host with an empty or
    over-long DNS label is refused as well. Pure: no I/O. A non-HTTP(S)
    scheme raises ``MediaUrlSchemeError`` (``MediaUrlNotHttpError`` when the
    scheme is not quoted); a URL with characters parsers disagree on, or one
    requests cannot prepare, raises ``MediaUrlMalformedError``.
    """
    # Raised after, not inside, the except blocks below: the caught
    # ValueError's text can quote the netloc, password included.
    try:
        scheme = urllib.parse.urlsplit(url).scheme.lower()
    except ValueError:
        scheme = None
    if scheme is None:
        logger.warning("Media URL refused (unparseable): %s", _log_url(url))
        raise MediaUrlMalformedError()
    if scheme not in ("http", "https"):
        raise _scheme_error(url, scheme)

    if _WHITESPACE_OR_CONTROL_RE.search(url) or not _SCHEME_PREFIX_RE.match(url):
        logger.warning("Media URL refused (ambiguous syntax): %s", _log_url(url))
        raise MediaUrlMalformedError()
    authority = re.split(r"[/?#]", url.split("://", 1)[1], maxsplit=1)[0]
    if any(char in authority for char in _AMBIGUOUS_AUTHORITY_CHARS):
        logger.warning("Media URL refused (ambiguous authority): %s", _log_url(url))
        raise MediaUrlMalformedError()

    failure: Optional[str] = None
    first = settled = check = ""
    try:
        first = _prepare_once(url)
        settled = _prepare_once(first)
        check = _prepare_once(settled)
    except Exception as exc:
        failure = type(exc).__name__
    if failure is not None:
        logger.warning(
            "Media URL refused (requests cannot prepare it, %s): %s", failure, _log_url(url)
        )
        raise MediaUrlMalformedError()
    if check != settled:
        logger.warning("Media URL refused (unstable preparation): %s", _log_url(url))
        raise MediaUrlMalformedError()
    if urllib.parse.urlsplit(settled)[:2] != urllib.parse.urlsplit(first)[:2]:
        logger.warning("Media URL refused (authority changed in preparation): %s", _log_url(url))
        raise MediaUrlMalformedError()
    if not _host_labels_ok(urllib.parse.urlsplit(settled).hostname or ""):
        # requests accepts these, but the IDNA codec getaddrinfo uses raises
        # UnicodeError ("label empty or too long") instead of resolving.
        logger.warning("Media URL refused (empty or over-long host label): %s", _log_url(settled))
        raise MediaUrlMalformedError()
    return settled


def _prepare_once(url: str) -> str:
    from requests.models import PreparedRequest

    prepared = PreparedRequest()
    prepared.prepare_url(url, None)
    return prepared.url


# Characters that would end the host or put something else in front of it.
_NOT_IN_A_HOST = ("/", "?", "#", "@", ":", "[", "]", *_AMBIGUOUS_AUTHORITY_CHARS)


def prepared_host(host: object) -> Optional[str]:
    """The host name ``prepare_url`` sends for a URL whose host is written
    ``host`` (``nas-büro.local`` -> ``xn--nas-bro-r2a.local``), or None.

    One requests preparation of ``http://<host>/`` is enough: ``prepare_url``
    refuses a URL whose host changes in a later one. None when ``host`` is
    not a bare host name (a port, userinfo, brackets, ...), cannot be
    prepared, or would be refused as malformed. Pure; never raises, logs
    nothing.
    """
    if not isinstance(host, str) or not host or _WHITESPACE_OR_CONTROL_RE.search(host):
        return None
    if any(char in host for char in _NOT_IN_A_HOST):
        return None
    try:
        prepared = _prepare_once(f"http://{host}/")
        sent = urllib.parse.urlsplit(prepared).hostname
    except Exception:
        return None
    if not sent or prepared != f"http://{sent}/" or not _host_labels_ok(sent):
        return None
    return sent


def _host_labels_ok(host: str) -> bool:
    """DNS label rules for a prepared (ASCII) host: no empty label except one
    trailing dot, none longer than 63 characters. IPv6 literals are exempt."""
    if ":" in host:
        return True
    labels = host[:-1].split(".") if host.endswith(".") else host.split(".")
    return all(0 < len(label) <= 63 for label in labels)


_MAX_SHOWN_SCHEME = 16
# Server-controlled text (reason phrase, Content-Encoding) quoted in an error.
_MAX_SERVER_TEXT = 80


def _scheme_error(url: str, scheme: str) -> MediaUrlSchemeError:
    """The error for a non-http(s) URL. Its message also reaches the log
    through the handler-error line, so the scheme is quoted only when it is
    short and written as ``scheme://``: in ``alice:PASSWORD@host`` the
    "scheme" is a user name."""
    if scheme and len(scheme) <= _MAX_SHOWN_SCHEME and url[len(scheme):len(scheme) + 3] == "://":
        return MediaUrlSchemeError(scheme)
    return MediaUrlNotHttpError()


_LOG_SCHEME_RE = re.compile(r"^(https?):", re.IGNORECASE)
# Anything up to an "@" in the path could be userinfo a parser misplaced.
_LOG_USERINFO_RE = re.compile(r"[^/]*@")


def _is_unsafe_for_log(char: str) -> bool:
    """Characters that could forge or hide log content: everything
    ``str.isprintable`` rejects (Cc incl. C1 and NEL, Cf incl. bidi
    overrides, Zl, Zp, Zs other than space, unassigned and surrogates)."""
    return not char.isprintable()


def _escape_for_log(text: str) -> str:
    return "".join(
        char.encode("unicode_escape").decode("ascii") if _is_unsafe_for_log(char) else char
        for char in text
    )


def _log_url(url: str) -> str:
    """A log-safe form of ``url``: ``scheme://host[:port]/path``.

    Never credentials, query or fragment (pre-signed URLs carry their secret
    in the query), every non-printable character escaped. Only an http(s)
    URL with an authority that can be read unambiguously is shown; anything
    else is a placeholder that names no host: a URL with another scheme, no
    ``//``, an authority containing a backslash, ``%``, whitespace or any
    non-printable character, an unparseable authority or no host. A parse of
    such a URL could name a host that was never involved, or put the userinfo
    into the path.
    """
    match = _LOG_SCHEME_RE.match(url)
    if match is None:
        return "<non-http URL>"
    scheme = match.group(1).lower()
    if not _SCHEME_PREFIX_RE.match(url):
        return f"<{scheme} URL without a //authority>"
    authority = re.split(r"[/?#]", url.split("://", 1)[1], maxsplit=1)[0]
    if (
        _WHITESPACE_OR_CONTROL_RE.search(authority)
        or any(char in authority for char in _AMBIGUOUS_AUTHORITY_CHARS)
        or any(_is_unsafe_for_log(char) for char in authority)
    ):
        return f"<{scheme} URL with an ambiguous authority>"
    try:
        parts = urllib.parse.urlsplit(url)
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return f"<{scheme} URL with an unparseable authority>"
    if not host:
        return f"<{scheme} URL without a host>"
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    path = _escape_for_log(_LOG_USERINFO_RE.sub("***@", parts.path))
    return f"{scheme}://{netloc}{path}"[:300]


# ---------------------------------------------------------------------------
# Blocking download (worker thread)
# ---------------------------------------------------------------------------

class _Redirect(Exception):
    """Raised by the response hook to hand a redirect back to the hop loop."""

    def __init__(self, target: Optional[str]) -> None:
        super().__init__()
        self.target = target


def _stop_at_redirect(session: Any) -> Callable[..., None]:
    """A requests ``response`` hook that refuses to let requests follow redirects.

    requests dispatches session hooks for every response inside
    ``Session.send``, before ``resolve_redirects`` would read the redirect's
    body and send the next request; raising here ends ``HttpClient.get`` with
    the absolute redirect target instead (``None`` when the Location cannot
    be resolved against the response URL, e.g. ``//[``).
    """

    def hook(response: Any, *args: Any, **kwargs: Any) -> None:
        if not response.is_redirect:
            return None
        target: Optional[str]
        try:
            location = session.get_redirect_target(response)
            target, _fragment = urllib.parse.urldefrag(
                urllib.parse.urljoin(response.url, location)
            )
        except ValueError:
            target = None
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
            target: Optional[str] = url
            # The prepared form of the client's URL: logs name the host as it
            # is sent (punycode), never the client's raw spelling of it.
            origin = ""
            for hop in range(self._limits.max_redirects + 1):
                prepared = self._check_target(target, hop, origin, deadline, teardown, shown)
                if hop == 0:
                    origin = prepared
                redirected = False
                try:
                    response = self._send(client, prepared, origin, deadline, teardown, shown)
                except _Redirect as redirect:
                    redirected, target = True, redirect.target
                if redirected:
                    if target is None:
                        logger.warning(
                            "Media URL redirect refused: url=%s, from=%s, reason=unreadable Location",
                            _log_url(origin), _log_url(prepared),
                        )
                        raise MediaRedirectMalformedError(shown)
                    continue
                try:
                    return self._read_body(response, prepared, origin, deadline, teardown, shown)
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
        self, target: str, hop: int, origin: str, deadline: float, teardown: _Teardown, shown: str
    ) -> str:
        self._remaining(deadline, teardown, shown)
        refusal: Optional[HandlerError] = None
        prepared: Optional[str] = None
        try:
            prepared = prepare_url(target)
            self._validate_url(prepared)
        except HandlerError as exc:
            refusal = exc
        if refusal is None and prepared is not None:
            return prepared
        # Raised outside the handler, and with the refusal's own links cut:
        # the validator may have raised it while handling a parse or DNS error
        # whose text can quote the URL.
        refusal.__cause__ = refusal.__context__ = None
        if hop == 0:
            raise refusal
        # The refusal's message can quote server-controlled text (the
        # redirect's scheme, which may really be a user name), so the log
        # gets a fixed description of the refusal kind instead.
        # A target that was prepared is logged as sent (punycode host); one
        # that could not be prepared gets _log_url's placeholder/escaped form.
        logger.warning(
            "Media URL redirect refused: url=%s, redirect_target=%s, reason=%s",
            _log_url(origin),
            _log_url(prepared if prepared is not None else target),
            _refusal_reason(refusal),
        )
        if isinstance(refusal, MediaUrlMalformedError):
            raise MediaRedirectMalformedError(shown)
        raise MediaRedirectBlockedError(shown)

    def _send(
        self,
        client: HttpClientLike,
        prepared: str,
        origin: str,
        deadline: float,
        teardown: _Teardown,
        shown: str,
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
            error = self._network_error(exc, prepared, origin, deadline, teardown, shown)
        # Raised outside the handler: the library exception (its text holds
        # the full URL) must not ride along as __cause__/__context__.
        raise error

    def _read_body(
        self,
        response: Any,
        prepared: str,
        origin: str,
        deadline: float,
        teardown: _Teardown,
        shown: str,
    ) -> bytes:
        # A teardown that shut the socket mid-headers can leave requests with a
        # response built from the partial headers; never use it.
        self._remaining(deadline, teardown, shown)
        status = response.status_code
        # The reason phrase and Content-Encoding are server-controlled and end
        # up in the error message, which the handler-error line also logs:
        # bounded and escaped.
        if not 200 <= status < 300:
            raise MediaHttpStatusError(
                status, _escape_for_log((response.reason or "")[:_MAX_SERVER_TEXT]), shown
            )

        headers = response.headers
        encoding = headers.get("Content-Encoding", "").strip().lower()
        if encoding not in ("", "identity"):
            shown_encoding = _escape_for_log(encoding[:_MAX_SERVER_TEXT])
            raise MediaDownloadError(
                f"Server sent a compressed response (Content-Encoding: {shown_encoding})",
                hint="Only uncompressed downloads are supported; use a direct link to the file.",
                url=shown,
            )

        max_bytes = self._limits.max_bytes
        declared = _declared_length(headers)
        if declared is not None and declared > max_bytes:
            logger.warning(
                "Media URL download refused: url=%s, content_length=%d, limit=%d",
                _log_url(origin), declared, max_bytes,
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
            error: Optional[MediaDownloadError] = None
            try:
                chunk = read1(_CHUNK_SIZE, decode_content=False)
            except Exception as exc:
                error = self._network_error(exc, prepared, origin, deadline, teardown, shown)
            if error is not None:
                raise error  # outside the handler, as in _send
            if not chunk:
                break
            body.write(chunk)
            if body.tell() > max_bytes:
                logger.warning(
                    "Media URL download stopped at the size limit: url=%s, limit=%d",
                    _log_url(origin), max_bytes,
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
        self,
        exc: Exception,
        contacted: str,
        origin: str,
        deadline: float,
        teardown: _Teardown,
        shown: str,
    ) -> MediaDownloadError:
        # Library error text embeds the full URL (and any proxy URL), so
        # neither the client nor the log gets it: type and description only.
        # ``contacted`` is the hop that failed, which after a redirect is not
        # the URL the client asked for (``origin``, in its prepared form).
        logger.warning(
            "Media URL download failed: url=%s, contacting=%s, error=%s (%s)",
            _log_url(origin), _log_url(contacted), type(exc).__name__,
            _describe_network_error(exc),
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


def _refusal_reason(refusal: HandlerError) -> str:
    """A fixed, bounded description of why a URL was refused, for the log."""
    if isinstance(refusal, MediaUrlSchemeError):
        return "scheme is not http(s)"
    if isinstance(refusal, MediaUrlMalformedError):
        return "malformed or ambiguous URL"
    if isinstance(refusal, MediaUrlBlockedError):
        return "restricted network address"
    return type(refusal).__name__[:80]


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
    on_teardown_unavailable: Callable[[str], None] = _TEARDOWN_UNAVAILABLE,
) -> bytes:
    """Download ``url`` within ``limits`` without blocking the event loop.

    ``validate_url`` is called (on the worker thread, since it may resolve
    DNS) with the prepared form of the URL and of every redirect target before
    it is contacted, and must raise a HandlerError to refuse one. Returns the
    body; raises a HandlerError for every failure. Waiting stops at the
    deadline even if the worker is still blocked; the download is then torn
    down and its late result discarded. ``slots`` caps concurrent workers;
    ``on_teardown_unavailable`` is the one-time warning used when teardown
    cannot be installed.
    """
    shown = mask_url_credentials(url)
    # Pure syntax check first, so a bad URL gets its own error even when every
    # slot is busy. The worker prepares it again (same result) per hop.
    origin = prepare_url(url)
    if not slots.try_acquire():
        logger.warning("Media URL download refused: %d downloads in progress", slots.limit)
        raise MediaDownloadBusyError(slots.limit, shown)

    try:
        downloader = MediaDownloader(
            client_factory=client_factory,
            validate_url=validate_url,
            limits=limits,
            clock=clock,
            on_teardown_unavailable=on_teardown_unavailable,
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
            limits.timeout_seconds, _log_url(origin),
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
