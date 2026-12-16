"""Reading photo uploads from a request body as it arrives.

Starlette's own form parser keeps a whole upload before the route can look at it, so a huge file
would be read in full before being refused. This reader feeds the body chunk by chunk into the
multipart parser and gives up the moment a file passes the per-photo cap, the file count is
exceeded, or the whole body passes the request cap; the rest of the body is never read. The
client's file names and content types are ignored altogether.
"""

from collections.abc import AsyncIterable

from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header

from app.services.errors import InvalidInput, PhotoTooLarge
from app.services.photos import MAX_PHOTO_BYTES

FIELD_NAME = "photos"
MAX_FILES_PER_REQUEST = 5
# Room for the multipart framing and form fields around the files.
MAX_REQUEST_BYTES = MAX_FILES_PER_REQUEST * MAX_PHOTO_BYTES + 256 * 1024


class _Collector:
    """Collects the bytes of every non-empty `photos` file part; every other part is dropped unread."""

    def __init__(self) -> None:
        self.files: list[bytearray] = []
        self.current: bytearray | None = None
        self._headers: dict[bytes, bytes] = {}
        self._name = b""
        self._value = b""
        self.ended = False  # the closing `--boundary--` was seen: the body is complete

    def on_end(self) -> None:
        self.ended = True

    def on_part_begin(self) -> None:
        self._headers, self._name, self._value, self.current = {}, b"", b"", None

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._name += data[start:end]

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._value += data[start:end]

    def on_header_end(self) -> None:
        self._headers[self._name.lower()] = self._value
        self._name, self._value = b"", b""

    def on_headers_finished(self) -> None:
        _, params = parse_options_header(self._headers.get(b"content-disposition", b""))
        if params.get(b"name") == FIELD_NAME.encode() and params.get(b"filename"):
            if len(self.files) >= MAX_FILES_PER_REQUEST:
                raise InvalidInput(f"一次最多上傳 {MAX_FILES_PER_REQUEST} 張照片")
            self.current = bytearray()
            self.files.append(self.current)

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self.current is not None:
            self.current += data[start:end]
            if len(self.current) > MAX_PHOTO_BYTES:
                raise PhotoTooLarge("照片不可超過 10 MB")

    def on_part_end(self) -> None:
        self.current = None


def _boundary(content_type: str | None) -> bytes:
    media, params = parse_options_header(content_type or "")
    boundary = params.get(b"boundary")
    if media != b"multipart/form-data" or not boundary:
        raise InvalidInput("上傳格式錯誤")
    return boundary


async def read_photo_files(
    content_type: str | None, content_length: int | None, chunks: AsyncIterable[bytes]
) -> list[bytes]:
    """The photo files of a multipart form upload, as bytes, in order; none when no file was chosen."""
    if content_length is not None and content_length > MAX_REQUEST_BYTES:
        raise PhotoTooLarge("上傳內容過大")
    boundary = _boundary(content_type)
    collector = _Collector()
    try:
        parser = MultipartParser(
            boundary,
            {
                "on_part_begin": collector.on_part_begin,
                "on_header_field": collector.on_header_field,
                "on_header_value": collector.on_header_value,
                "on_header_end": collector.on_header_end,
                "on_headers_finished": collector.on_headers_finished,
                "on_part_data": collector.on_part_data,
                "on_part_end": collector.on_part_end,
                "on_end": collector.on_end,
            },
        )
        received = 0
        async for chunk in chunks:
            received += len(chunk)
            if received > MAX_REQUEST_BYTES:
                raise PhotoTooLarge("上傳內容過大")
            parser.write(chunk)
        parser.finalize()
        if not collector.ended:  # cut off before the closing boundary: a partial file must not be kept
            raise InvalidInput("上傳格式錯誤")
    except (MultipartParseError, ValueError) as e:
        if isinstance(e, (InvalidInput, PhotoTooLarge)):
            raise
        raise InvalidInput("上傳格式錯誤") from None
    return [bytes(f) for f in collector.files]
