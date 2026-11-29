from typing import Annotated, Any, Optional
import base64
from pathlib import Path

from pydantic import Field

from ....tool_decorator import Tool
from ....handler_wrappers import HandlerError, get_col
from ....media_download import DownloadedMedia
from ....media_validators import validate_media_file_path
from ....config import Config
from ._media_url_prefetch import (
    download_url_source,
    load_media_config,
    validate_store_request,
)


def _get_file_bytes(
    data: Optional[str],
    path: Optional[str],
    url: object,
    filename: str,
    config: Config,
) -> tuple[bytes, str]:
    """Get file bytes from one of three sources.

    Validates path inputs against security policies from config before
    performing any I/O. A URL source arrives already downloaded by the
    prefetch step.

    Returns:
        Tuple of (file_bytes, source_type)
    """
    if data is not None:
        try:
            return base64.b64decode(data), "base64"
        except Exception as e:
            raise HandlerError(
                f"Failed to decode base64 data: {e}",
                hint="Ensure the data is valid base64-encoded content",
                filename=filename,
            )

    if path is not None:
        # Validate before any filesystem I/O — checks MIME type and
        # directory confinement per addon config.
        resolved = validate_media_file_path(
            path,
            allowed_types=config.media_allowed_types or None,
            import_dir=config.media_import_dir or None,
        )

        if not resolved.exists():
            raise HandlerError(f"File not found: {path}", filename=filename)

        if not resolved.is_file():
            raise HandlerError(f"Path is not a file: {path}", filename=filename)

        try:
            return resolved.read_bytes(), "file"
        except Exception as e:
            raise HandlerError(
                f"Failed to read file: {e}",
                filename=filename,
                path=path,
            )

    if url is not None:
        if isinstance(url, DownloadedMedia):
            return url.content, "url"
        # Never download on the Qt main thread.
        raise HandlerError(
            "URL source was not downloaded before reaching the main thread",
            hint="This is an add-on bug; please report it",
            filename=filename,
        )

    raise HandlerError("No data source provided")


@Tool(
    "store_media_file",
    "Store a media file to Anki's collection.media folder. Accepts files via "
    "base64 data, local file path, or URL. Use this to add images, audio, or "
    "other media files that can be referenced in note fields. "
    "Returns the stored filename and full path. "
    "See https://docs.ankiweb.net/media.html for how Anki stores and references "
    "media. URL fetches to private-network addresses are blocked unless the host "
    "is listed in the media_allowed_hosts config.",
    title="Store Media File",
    write=True,
    destructive_hint=False,
    open_world_hint=True,
    prefetch=download_url_source,
)
def store_media_file(
    filename: Annotated[str, Field(description="Filename to store the media under")],
    data: Annotated[Optional[str], Field(description="Base64-encoded file content; mutually exclusive with path/url")] = None,
    path: Annotated[Optional[str], Field(description="Local file path to read from; mutually exclusive with data/url")] = None,
    url: Annotated[Optional[str], Field(description="URL to download the file from; mutually exclusive with data/path")] = None,
) -> dict[str, Any]:
    # By the time this runs on the main thread, the prefetch has replaced a
    # url string with its DownloadedMedia.
    col = get_col()

    config = load_media_config()
    filename = validate_store_request(filename, data, path, url, config)

    file_bytes, source_type = _get_file_bytes(data, path, url, filename, config)

    if not file_bytes:
        raise HandlerError("File data is empty", filename=filename)

    actual_filename = col.media.write_data(filename, file_bytes)
    media_dir = col.media.dir()
    full_path = str(Path(media_dir) / actual_filename)
    file_size = len(file_bytes)

    return {
        "filename": actual_filename,
        "filepath": full_path,
        "size": file_size,
        "message": f'Successfully stored media file "{actual_filename}" ({file_size} bytes)',
        "details": {
            "source_type": source_type,
            "original_filename": filename,
            "actual_filename": actual_filename,
        },
    }
