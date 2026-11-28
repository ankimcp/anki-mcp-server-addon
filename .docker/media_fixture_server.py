"""HTTP fixture server for tests/e2e/test_media_url_download.py (stdlib only).

Started in the background by entrypoint.sh inside the headless-Anki container,
so the add-on reaches it over the container's own loopback. It listens on
127.0.0.2:8765 -- the address .docker/config.json allow-lists in
media_allowed_hosts -- and on 127.0.0.1:8765, which stays blocked by the SSRF
check: a refused redirect to 127.0.0.1 would show up in the request counts if
it were ever followed.

Paths (every request is counted by its full path, except /count/ itself):
  /img/<name>.png            the 1x1 PNG below
  /redirect/<name>.png       302 to /img/<name>.png on this host
  /redirect-loopback/<name>  302 to http://127.0.0.1:8765/img/<name>
  /redirect-metadata/<name>  302 to http://169.254.169.254/latest/meta-data/
  /oversized.png             declares a 100 MB Content-Length, sends no body
  /stream-oversized.png      no Content-Length, streams 60 MB
  /count/<path>              a body of (requests so far to /<path>) + 1 bytes
  anything else              404
"""
from __future__ import annotations

import base64
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8765
HOSTS = ("127.0.0.2", "127.0.0.1")

TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAA"
    "DUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)
_MB = 1024 * 1024

_counts: dict[str, int] = {}
_counts_lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        path = self.path
        if path.startswith("/count/"):
            with _counts_lock:
                count = _counts.get(path[len("/count"):], 0)
            self._send(200, b"x" * (count + 1))
            return
        with _counts_lock:
            _counts[path] = _counts.get(path, 0) + 1

        try:
            if path.startswith("/img/"):
                self._send(200, TINY_PNG)
            elif path.startswith("/redirect/"):
                self._redirect("/img/" + path[len("/redirect/"):])
            elif path.startswith("/redirect-loopback/"):
                self._redirect(f"http://127.0.0.1:{PORT}/img/" + path[len("/redirect-loopback/"):])
            elif path.startswith("/redirect-metadata/"):
                self._redirect("http://169.254.169.254/latest/meta-data/")
            elif path == "/oversized.png":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(100 * _MB))
                self.end_headers()
            elif path == "/stream-oversized.png":
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                block = b"\0" * _MB
                for _ in range(60):
                    self.wfile.write(block)
            else:
                self.send_error(404)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _send(self, status: int, data: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", "image/png")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, location: str) -> None:
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        sys.stderr.write("media-fixture: " + (format % args) + "\n")


def main() -> None:
    servers = []
    for host in HOSTS:
        server = ThreadingHTTPServer((host, PORT), Handler)
        server.daemon_threads = True
        servers.append(server)
    for server in servers[1:]:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"media-fixture: listening on {', '.join(HOSTS)} port {PORT}", flush=True)
    servers[0].serve_forever()


if __name__ == "__main__":
    main()
