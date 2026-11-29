"""Local HTTP servers and an HTTP client for the media download unit tests.

The client is Anki's own ``anki.httpclient.HttpClient`` when it is importable,
otherwise a stand-in with the same shape built on a real ``requests`` session
(``requests`` is what ``HttpClient`` wraps, and what Anki ships). With
``ANKIMCP_TEST_ANKI_HTTPCLIENT=1`` the real one is required. Nothing here
mocks requests or urllib3: tests drive real sockets on 127.0.0.1.

Routes speak HTTP/1.0 (the body ends when the connection closes) unless they
switch to HTTP/1.1 themselves for chunked transfer encoding.
"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

import pytest
import requests

# Anything slower than this means a limit was not enforced.
GENEROUS_BOUND = 10.0
# How long a "never finishes" route waits before giving up on its own.
SERVER_HOLD = 30.0


class RequestsHttpClient:
    """Same surface and request shape as ``anki.httpclient.HttpClient``."""

    timeout = 60

    def __init__(self) -> None:
        self.session = requests.Session()

    def get(self, url: str, headers: dict[str, str] | None = None) -> requests.Response:
        if headers is None:
            headers = {}
        headers["User-Agent"] = "Anki test"
        return self.session.get(url, stream=True, headers=headers, timeout=self.timeout)

    def close(self) -> None:
        if self.session:
            self.session.close()
            self.session = None


# Set by the Anki version matrix CI job: the real HttpClient is then required,
# and a missing one is an error instead of a silent fallback to the stand-in.
REQUIRE_ANKI_HTTPCLIENT = os.environ.get("ANKIMCP_TEST_ANKI_HTTPCLIENT") == "1"


def client_factory() -> Any:
    try:
        from anki.httpclient import HttpClient
    except ImportError:
        if REQUIRE_ANKI_HTTPCLIENT:
            raise
        client = RequestsHttpClient()
    else:
        client = HttpClient()
    # Never let a developer's proxy environment route loopback traffic.
    client.session.trust_env = False
    return client


Route = Callable[[BaseHTTPRequestHandler, "Server"], None]


class Server:
    """A loopback HTTP server whose paths (query ignored) are served by ``routes``."""

    def __init__(self, routes: dict[str, Route]) -> None:
        self.routes = routes
        self.stop = threading.Event()
        self.requests: list[tuple[str, dict[str, str]]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                outer.requests.append((self.path, dict(self.headers)))
                route = outer.routes.get(self.path.split("?", 1)[0])
                try:
                    if route is None:
                        self.send_error(404)
                    else:
                        route(self, outer)
                except (BrokenPipeError, ConnectionResetError):
                    pass

            def log_message(self, *args: Any) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self._thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self._thread.start()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"

    def paths(self) -> list[str]:
        return [path for path, _ in self.requests]

    def close(self) -> None:
        self.stop.set()
        self.httpd.shutdown()
        self.httpd.server_close()
        self._thread.join(GENEROUS_BOUND)


@pytest.fixture
def serve():
    servers: list[Server] = []

    def start(routes: dict[str, Route]) -> Server:
        server = Server(routes)
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.close()


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

def body(data: bytes, *, content_length: bool = True, headers: dict[str, str] | None = None) -> Route:
    def route(h: BaseHTTPRequestHandler, _srv: Server) -> None:
        h.send_response(200)
        h.send_header("Content-Type", "image/png")
        if content_length:
            h.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            h.send_header(name, value)
        h.end_headers()
        h.wfile.write(data)

    return route


def redirect(location: str, status: int = 302, *, hold_body: bool = False) -> Route:
    # send_header encodes latin-1 only. A real server puts a non-latin-1
    # Location on the wire as raw UTF-8 bytes; re-spelling those bytes as a
    # latin-1 string makes send_header emit exactly them. A latin-1-encodable
    # location (all ASCII ones included) is sent as before.
    try:
        location.encode("latin-1")
        wire_location = location
    except UnicodeEncodeError:
        wire_location = location.encode("utf-8").decode("latin-1")

    def route(h: BaseHTTPRequestHandler, srv: Server) -> None:
        h.send_response(status)
        h.send_header("Location", wire_location)
        if hold_body:
            # A redirect that promises a huge body and never sends it: only a
            # client that reads redirect bodies would get stuck on it.
            h.send_header("Content-Length", str(100 * 1024 * 1024))
            h.end_headers()
            srv.stop.wait(SERVER_HOLD)
            return
        h.send_header("Content-Length", "0")
        h.end_headers()

    return route


def endless(h: BaseHTTPRequestHandler, srv: Server) -> None:
    """No Content-Length, writes until the client goes away."""
    h.send_response(200)
    h.end_headers()
    chunk = b"x" * 16384
    while not srv.stop.is_set():
        h.wfile.write(chunk)


def trickle(h: BaseHTTPRequestHandler, srv: Server) -> None:
    """One body byte every 50 ms: never silent long enough for a socket timeout."""
    h.send_response(200)
    h.send_header("Content-Length", "100000")
    h.end_headers()
    for _ in range(100000):
        if srv.stop.wait(0.05):
            return
        h.wfile.write(b"x")


def header_trickle(h: BaseHTTPRequestHandler, srv: Server) -> None:
    """A status line, then one header byte every 50 ms, never ending the headers."""
    h.wfile.write(b"HTTP/1.0 200 OK\r\nX-Pad: ")
    while not srv.stop.wait(0.05):
        h.wfile.write(b"a")


def endless_continue(h: BaseHTTPRequestHandler, srv: Server) -> None:
    """Interim ``100 Continue`` responses at full speed, never a final one."""
    burst = b"HTTP/1.1 100 Continue\r\n\r\n" * 64
    while not srv.stop.is_set():
        h.wfile.write(burst)


def slow_first_byte(h: BaseHTTPRequestHandler, srv: Server) -> None:
    srv.stop.wait(SERVER_HOLD)


def huge_declared_length(h: BaseHTTPRequestHandler, srv: Server) -> None:
    h.send_response(200)
    h.send_header("Content-Length", str(10 * 1024 * 1024))
    h.end_headers()
    srv.stop.wait(SERVER_HOLD)


def truncated(h: BaseHTTPRequestHandler, _srv: Server) -> None:
    h.send_response(200)
    h.send_header("Content-Length", "100")
    h.end_headers()
    h.wfile.write(b"x" * 50)


def _start_chunked(h: BaseHTTPRequestHandler) -> None:
    h.protocol_version = "HTTP/1.1"
    h.send_response(200)
    h.send_header("Transfer-Encoding", "chunked")
    h.send_header("Connection", "close")
    h.end_headers()


def _chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


def chunked(parts: list[bytes]) -> Route:
    def route(h: BaseHTTPRequestHandler, _srv: Server) -> None:
        _start_chunked(h)
        for part in parts:
            h.wfile.write(_chunk(part))
        h.wfile.write(b"0\r\n\r\n")

    return route


def chunked_endless(h: BaseHTTPRequestHandler, srv: Server) -> None:
    _start_chunked(h)
    part = _chunk(b"y" * 16384)
    while not srv.stop.is_set():
        h.wfile.write(part)


def chunked_truncated(h: BaseHTTPRequestHandler, _srv: Server) -> None:
    """One chunk, then the connection closes without the terminating chunk."""
    _start_chunked(h)
    h.wfile.write(_chunk(b"hello"))


# ---------------------------------------------------------------------------
# Waiting helpers
# ---------------------------------------------------------------------------

async def wait_until(predicate: Callable[[], bool], timeout: float = GENEROUS_BOUND) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()
