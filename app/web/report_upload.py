"""Reading an uploaded EC report (xlsx or CSV) from a request body as it arrives.

Shared by the item import and the reconciliation page: both feed what this returns to
`catalog.parse_ec_report`, which does the format checks.
"""

from fastapi import Request
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser

from app.services import catalog
from app.services.errors import ReportFormatError

CHUNK_SIZE = 64 * 1024
MULTIPART_OVERHEAD = 64 * 1024  # boundary and part headers around the file bytes
TOO_LARGE = "檔案超過 10 MB 上限"


async def _limited_stream(request: Request):
    """The request body, aborted as soon as it passes the cap (plus multipart framing)."""
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > catalog.MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD:
            raise ReportFormatError(TOO_LARGE)
        yield chunk


async def read_report_upload(request: Request) -> tuple[bytes, str] | None:
    """The uploaded file's bytes and name, read in chunks; None when no file was sent."""
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > catalog.MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD:
        raise ReportFormatError(TOO_LARGE)
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        return None
    try:
        form = await MultiPartParser(request.headers, _limited_stream(request)).parse()
    except MultiPartException:
        return None
    upload = form.get("file")
    if not isinstance(upload, UploadFile):
        return None
    try:
        data = bytearray()
        while chunk := await upload.read(CHUNK_SIZE):
            data += chunk
            if len(data) > catalog.MAX_UPLOAD_BYTES:
                raise ReportFormatError(TOO_LARGE)
        return bytes(data), upload.filename or ""
    finally:
        await form.close()
