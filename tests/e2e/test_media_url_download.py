"""E2E tests for store_media_file's URL source, downloading for real.

The add-on fetches from ``.docker/media_fixture_server.py``, which
``.docker/entrypoint.sh`` starts inside the container on 127.0.0.2:8765 (and
127.0.0.1:8765). ``.docker/config.json`` allow-lists only ``127.0.0.2`` in
``media_allowed_hosts``; 127.0.0.1 stays blocked, as
test_media_security.py's loopback test expects.

The fixture server exposes per-path request counts as the SIZE of the body
of ``/count/<path>``: count + 1 bytes. Tests read it by storing that URL and
looking at the returned ``size`` -- no new tool, no host access to the
container. Every test uses its own uuid-named paths and files, deletes what it
stored, and does not depend on order.

Slow cases (deadline, trickling servers) are covered by the unit tests only.
"""
from __future__ import annotations

import base64

import pytest

from .conftest import unique_id
from .helpers import call_tool

FIXTURE = "http://127.0.0.2:8765"
BLOCKED_LOOPBACK = "http://127.0.0.1:8765"

# The exact bytes the fixture server serves for /img/<name>.png.
TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAA"
    "DUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def store_url(filename: str, url: str) -> dict:
    return call_tool("store_media_file", {"filename": filename, "url": url})


def stored_names(uid: str) -> list[str]:
    return call_tool("get_media_files_names", {"pattern": f"*{uid}*"})["files"]


def delete_media(filename: str) -> None:
    result = call_tool("delete_media_file", {"filename": filename})
    assert result.get("isError") is not True, f"cleanup of {filename} failed: {result}"


def request_count(path: str) -> int:
    """How many requests the fixture server has seen for ``path``."""
    filename = f"e2e_url_count_{unique_id()}.png"
    result = store_url(filename, f"{FIXTURE}/count{path}")
    assert result.get("isError") is not True, f"reading the request count failed: {result}"
    try:
        return result["size"] - 1
    finally:
        delete_media(result["filename"])


@pytest.fixture(scope="module", autouse=True)
def fixture_server_reachable():
    """Fail every test in this file loudly when the fixture server is not up."""
    filename = f"e2e_url_ping_{unique_id()}.png"
    result = store_url(filename, f"{FIXTURE}/img/ping.png")
    if result.get("isError") is True:
        pytest.fail(
            "The media fixture server is not reachable from inside the Anki "
            "container (expected at 127.0.0.2:8765, started by "
            ".docker/entrypoint.sh, allow-listed in .docker/config.json); look "
            "for 'media-fixture' lines in the container log (make e2e-logs-dump). "
            f"store_media_file returned: {result}",
            pytrace=False,
        )
    delete_media(result["filename"])


class TestMediaUrlDownload:
    def test_downloads_and_stores_the_file(self):
        uid = unique_id()
        filename = f"e2e_url_{uid}.png"
        result = store_url(filename, f"{FIXTURE}/img/{uid}.png")
        assert result.get("isError") is not True, f"download failed: {result}"
        try:
            assert result["filename"] == filename
            assert result["size"] == len(TINY_PNG)
            assert result["filepath"].endswith(filename)
            assert result["details"]["source_type"] == "url"
            assert result["details"]["original_filename"] == filename
            assert stored_names(uid) == [filename]
            assert request_count(f"/img/{uid}.png") == 1
        finally:
            delete_media(result["filename"])
        assert stored_names(uid) == []

    def test_redirect_on_the_allowed_host_is_followed(self):
        uid = unique_id()
        filename = f"e2e_url_{uid}.png"
        result = store_url(filename, f"{FIXTURE}/redirect/{uid}.png")
        assert result.get("isError") is not True, f"redirected download failed: {result}"
        try:
            assert result["size"] == len(TINY_PNG)
            assert result["details"]["source_type"] == "url"
            assert stored_names(uid) == [filename]
            assert request_count(f"/redirect/{uid}.png") == 1
            assert request_count(f"/img/{uid}.png") == 1
        finally:
            delete_media(result["filename"])

    @pytest.mark.parametrize("route", ["redirect-loopback", "redirect-metadata"])
    def test_redirect_to_a_blocked_address_is_refused(self, route: str):
        uid = unique_id()
        result = store_url(f"e2e_url_{uid}.png", f"{FIXTURE}/{route}/{uid}.png")
        assert result.get("isError") is True, f"expected a refused redirect, got: {result}"
        assert "redirect target is blocked" in str(result).lower(), result
        assert stored_names(uid) == []
        # The loopback target is the fixture server itself on 127.0.0.1: had
        # the redirect been followed, this count would be 1.
        assert request_count(f"/img/{uid}.png") == 0

    @pytest.mark.parametrize(
        "path", ["/oversized.png", "/stream-oversized.png"],
        ids=["declared_length", "streamed_without_length"],
    )
    def test_body_over_the_size_cap_is_refused(self, path: str):
        uid = unique_id()
        result = store_url(f"e2e_url_{uid}.png", f"{FIXTURE}{path}")
        assert result.get("isError") is True, f"expected a size-cap error, got: {result}"
        text = str(result)
        assert "larger than the 50 MB download limit" in text, result
        assert "limit_exceeded" in text, result
        assert stored_names(uid) == []

    def test_http_error_status_is_a_structured_error(self):
        uid = unique_id()
        result = store_url(f"e2e_url_{uid}.png", f"{FIXTURE}/missing/{uid}.png")
        assert result.get("isError") is True, f"expected an HTTP error, got: {result}"
        text = str(result)
        assert "HTTP error downloading file: 404" in text, result
        assert "context" in text and f"e2e_url_{uid}.png" in text, result
        assert stored_names(uid) == []

    def test_disallowed_filename_is_rejected_before_any_request(self):
        uid = unique_id()
        path = f"/img/{uid}.png"
        result = store_url(f"e2e_url_{uid}.txt", f"{FIXTURE}{path}")
        assert result.get("isError") is True, f"expected a file type error, got: {result}"
        assert "file type not allowed" in str(result).lower(), result
        assert request_count(path) == 0

        # Positive control: the same URL with an allowed filename is fetched
        # and counted, so a zero above really means "never requested".
        stored = store_url(f"e2e_url_{uid}.png", f"{FIXTURE}{path}")
        assert stored.get("isError") is not True, stored
        try:
            assert request_count(path) == 1
        finally:
            delete_media(stored["filename"])
