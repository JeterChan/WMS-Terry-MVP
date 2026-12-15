"""Reading photo uploads from a request body as it arrives.

Starlette's own form parser keeps a whole upload before the route can look at it, so a huge file
would be read in full before being refused. This reader feeds the body chunk by chunk into the
multipart parser and gives up the moment a file passes the per-photo cap, the file count is
exceeded, or the whole body passes the request cap; the rest of the body is never read. The
client's file names and content types are ignored altogether.
"""

from collections.abc import AsyncIterable
from dataclasses import dataclass, field

from python_multipart.exceptions import MultipartParseError
from python_multipart.multipart import MultipartParser, parse_options_header

from app.services.errors import InvalidInput, PhotoTooLarge
from app.services.photos import MAX_PHOTO_BYTES

FIELD_NAME = "photos"
MAX_FILES_PER_REQUEST = 5
# The longest a small text field next to the photos may be (a feedback note is at most 1000 characters).
MAX_FIELD_BYTES = 8 * 1024
# Room for the multipart framing and form fields around the files.
MAX_REQUEST_BYTES = MAX_FILES_PER_REQUEST * MAX_PHOTO_BYTES + 256 * 1024


@dataclass
class Upload:
    """A multipart form: its named small text fields, and the bytes of its photo files in order."""

    fields: dict[str, str] = field(default_factory=dict)
    files: list[bytes] = field(default_factory=list)


class _Collector:
    """Collects the bytes of every non-empty `photos` file part and of the named small text fields.

    Every other part is dropped unread.
    """

    def __init__(self, field_names: tuple[str, ...] = ()) -> None:
        self.files: list[bytearray] = []
        self.current: bytearray | None = None
        self.field_names = {n.encode() for n in field_names}
        self.fields: dict[bytes, bytearray] = {}
        self.current_field: bytearray | None = None
        self._headers: dict[bytes, bytes] = {}
        self._name = b""
        self._value = b""
        self.ended = False  # the closing `--boundary--` was seen: the body is complete

    def on_end(self) -> None:
        self.ended = True

    def on_part_begin(self) -> None:
        self._headers, self._name, self._value, self.current, self.current_field = {}, b"", b"", None, None

    def on_header_field(self, data: bytes, start: int, end: int) -> None:
        self._name += data[start:end]

    def on_header_value(self, data: bytes, start: int, end: int) -> None:
        self._value += data[start:end]

    def on_header_end(self) -> None:
        self._headers[self._name.lower()] = self._value
        self._name, self._value = b"", b""

    def on_headers_finished(self) -> None:
        _, params = parse_options_header(self._headers.get(b"content-disposition", b""))
        name = params.get(b"name")
        if name == FIELD_NAME.encode() and params.get(b"filename"):
            if len(self.files) >= MAX_FILES_PER_REQUEST:
                raise InvalidInput(f"一次最多上傳 {MAX_FILES_PER_REQUEST} 張照片")
            self.current = bytearray()
            self.files.append(self.current)
        elif name in self.field_names and b"filename" not in params:
            if name in self.fields:
                raise InvalidInput("上傳格式錯誤")
            self.current_field = self.fields[name] = bytearray()

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self.current is not None:
            self.current += data[start:end]
            if len(self.current) > MAX_PHOTO_BYTES:
                raise PhotoTooLarge("照片不可超過 10 MB")
        elif self.current_field is not None:
            self.current_field += data[start:end]
            if len(self.current_field) > MAX_FIELD_BYTES:
                raise InvalidInput("欄位內容過長")

    def on_part_end(self) -> None:
        self.current = None
        self.current_field = None


def _boundary(content_type: str | None) -> bytes:
    media, params = parse_options_header(content_type or "")
    boundary = params.get(b"boundary")
    if media != b"multipart/form-data" or not boundary:
        raise InvalidInput("上傳格式錯誤")
    return boundary


async def read_upload(
    content_type: str | None,
    content_length: int | None,
    chunks: AsyncIterable[bytes],
    fields: tuple[str, ...] = (),
) -> Upload:
    """The photo files of a multipart form upload, plus the named small text fields, read as it arrives."""
    if content_length is not None and content_length > MAX_REQUEST_BYTES:
        raise PhotoTooLarge("上傳內容過大")
    boundary = _boundary(content_type)
    collector = _Collector(fields)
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
    try:
        texts = {name.decode(): bytes(raw).decode("utf-8") for name, raw in collector.fields.items()}
    except UnicodeDecodeError:
        raise InvalidInput("上傳格式錯誤") from None
    return Upload(texts, [bytes(f) for f in collector.files])


async def read_photo_files(
    content_type: str | None, content_length: int | None, chunks: AsyncIterable[bytes]
) -> list[bytes]:
    """The photo files of a multipart form upload, as bytes, in order; none when no file was chosen."""
    return (await read_upload(content_type, content_length, chunks)).files
