"""The streaming reader for photo uploads: caps are enforced while the body arrives, not after."""

import asyncio
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.services.errors import InvalidInput, PhotoTooLarge
from app.web.upload import MAX_FIELD_BYTES, MAX_FILES_PER_REQUEST, MAX_REQUEST_BYTES, read_photo_files, read_upload

BOUNDARY = "xBoUnDaRyx"
CT = f"multipart/form-data; boundary={BOUNDARY}"
MB = 1024 * 1024


def part(filename, data: bytes, name="photos") -> bytes:
    disposition = f'form-data; name="{name}"' + (f'; filename="{filename}"' if filename is not None else "")
    return (f"--{BOUNDARY}\r\nContent-Disposition: {disposition}\r\n").encode() + b"Content-Type: image/jpeg\r\n\r\n" + data + b"\r\n"


def body(*parts: bytes) -> bytes:
    return b"".join(parts) + f"--{BOUNDARY}--\r\n".encode()


class Chunks:
    """An async byte stream that remembers how much of it was actually pulled."""

    def __init__(self, data: bytes, size: int = 64 * 1024, total: int | None = None):
        self.data, self.size, self.pulled = data, size, 0
        self.total = total if total is not None else len(data)

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        sent = 0
        while sent < self.total:
            chunk = (self.data[sent : sent + self.size] or b"x" * self.size)[: self.total - sent]
            sent += len(chunk)
            self.pulled += len(chunk)
            yield chunk


def run(coro):
    """Run a coroutine on its own loop in its own thread (the e2e tests leave a loop running in this one)."""
    with ThreadPoolExecutor(1) as pool:
        return pool.submit(asyncio.run, coro).result()


def read(raw: bytes, content_type=CT, length="auto", chunk=64 * 1024):
    stream = Chunks(raw, chunk)
    n = len(raw) if length == "auto" else length
    return run(read_photo_files(content_type, n, stream)), stream


def test_reads_each_uploaded_file_whatever_the_chunking():
    raw = body(part("a.jpg", b"AAAA" * 100), part("b.png", b"BBBB" * 100), part("c.png", b"C"))
    for chunk in (1, 7, 64 * 1024):
        files, _ = read(raw, chunk=chunk)
        assert files == [b"AAAA" * 100, b"BBBB" * 100, b"C"]


def test_a_file_input_left_empty_is_no_file_and_other_fields_are_ignored():
    raw = body(part("", b""), part(None, b"hello", name="note"))
    assert read(raw)[0] == []


def test_a_part_with_another_field_name_is_ignored():
    assert read(body(part("a.jpg", b"AAAA", name="other")))[0] == []


def test_the_client_file_name_does_not_matter():
    files, _ = read(body(part("../../etc/passwd", b"AAAA")))
    assert files == [b"AAAA"]


def test_a_file_over_the_cap_stops_the_read_at_once():
    big = 10 * MB + 1
    raw = body(part("a.jpg", b"x" * big))
    stream = Chunks(raw, total=500 * MB)  # the client keeps sending far more
    with pytest.raises(PhotoTooLarge):
        run(read_photo_files(CT, None, stream))
    assert stream.pulled < 10 * MB + 256 * 1024  # the rest of the body was never read


def test_a_file_of_exactly_the_cap_is_read():
    files, _ = read(body(part("a.jpg", b"x" * (10 * MB))), chunk=MB)
    assert len(files[0]) == 10 * MB


def test_a_declared_length_over_the_cap_reads_nothing():
    stream = Chunks(b"x", total=10 * MB)
    with pytest.raises(PhotoTooLarge):
        run(read_photo_files(CT, MAX_REQUEST_BYTES + 1, stream))
    assert stream.pulled == 0


def test_a_body_that_outgrows_its_declared_length_is_cut_off():
    opening = f'--{BOUNDARY}\r\nContent-Disposition: form-data; name="note"\r\n\r\n'.encode()
    stream = Chunks(opening, total=500 * MB)  # no length declared (chunked); an ignored field that never ends
    with pytest.raises(PhotoTooLarge):
        run(read_photo_files(CT, None, stream))
    assert stream.pulled <= MAX_REQUEST_BYTES + 64 * 1024


def test_too_many_files_in_one_request():
    raw = body(*[part("a.jpg", b"A")] * (MAX_FILES_PER_REQUEST + 1))
    with pytest.raises(InvalidInput):
        read(raw)
    assert len(read(body(*[part("a.jpg", b"A")] * MAX_FILES_PER_REQUEST))[0]) == MAX_FILES_PER_REQUEST


@pytest.mark.parametrize("content_type", [None, "", "application/json", "multipart/form-data", "text/plain; boundary=x"])
def test_anything_but_a_multipart_form_is_refused(content_type):
    with pytest.raises(InvalidInput):
        read(b"{}", content_type=content_type)


def test_a_damaged_body_is_refused_not_crashed():
    for raw in (b"garbage", f"--{BOUNDARY}\r\nContent-Disposition: form-data; name=\"photos\"; filename=\"a\"\r\n".encode(), b""):
        try:
            files, _ = read(raw)
        except InvalidInput:
            continue
        assert files == []


@pytest.mark.parametrize(
    "tail",
    [b"", b"\r\n", f"\r\n--{BOUNDARY}".encode(), f"\r\n--{BOUNDARY}-".encode(), f"\r\n--{BOUNDARY}--".encode()[:-1]],
)
def test_a_body_cut_before_its_closing_boundary_is_refused(tail):
    raw = b"".join([part("a.jpg", b"AAAA" * 10)])[: -len(b"\r\n")] + tail
    with pytest.raises(InvalidInput):
        read(raw)


def test_the_closing_boundary_may_be_followed_by_a_trailing_newline():
    raw = body(part("a.jpg", b"AAAA")) + b"\r\n"
    assert read(raw)[0] == [b"AAAA"]


# ---- a form with a few small text fields next to the photos (the feedback form) -------------------


def read_form(raw: bytes, fields=("screen", "text"), content_type=CT, chunk=64 * 1024):
    stream = Chunks(raw, chunk)
    return run(read_upload(content_type, len(raw), stream, fields)), stream


def test_reads_the_named_text_fields_and_the_photos_whatever_the_chunking():
    raw = body(
        part(None, "/loans/1".encode(), name="screen"),
        part(None, "冠亞暫存倉 不符".encode(), name="text"),
        part("a.jpg", b"AAAA" * 10),
        part(None, b"x", name="ignored"),
    )
    for chunk in (1, 5, 64 * 1024):
        upload, _ = read_form(raw, chunk=chunk)
        assert upload.fields == {"screen": "/loans/1", "text": "冠亞暫存倉 不符"}
        assert upload.files == [b"AAAA" * 10]


def test_a_missing_field_is_simply_absent_and_an_unchosen_photo_is_no_file():
    upload, _ = read_form(body(part(None, b"hi", name="text"), part("", b"")))
    assert upload.fields == {"text": "hi"} and upload.files == []


def test_a_text_field_over_the_cap_is_refused_while_it_arrives():
    raw = body(part(None, b"x" * (MAX_FIELD_BYTES + 1), name="text"))
    with pytest.raises(InvalidInput):
        read_form(raw, chunk=1024)


def test_a_text_field_that_is_not_utf8_is_refused():
    with pytest.raises(InvalidInput):
        read_form(body(part(None, b"\xff\xfe\xfa", name="text")))


def test_a_field_sent_twice_is_refused():
    with pytest.raises(InvalidInput):
        read_form(body(part(None, b"a", name="text"), part(None, b"b", name="text")))


def test_a_file_sent_in_a_text_field_is_not_read_as_text():
    # a part that carries a file name is a file, whatever its field name
    upload, _ = read_form(body(part("t.txt", b"hello", name="text")))
    assert upload.fields == {} and upload.files == []
