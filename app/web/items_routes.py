from fastapi import APIRouter, Depends, Request
from starlette.datastructures import UploadFile
from starlette.formparsers import MultiPartException, MultiPartParser
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.models import User
from app.repositories import Repositories
from app.services import catalog
from app.services.errors import ReportFormatError
from app.web.templating import templates

router = APIRouter()

LIST_LIMIT = 200
CHUNK_SIZE = 64 * 1024
MULTIPART_OVERHEAD = 64 * 1024  # boundary and part headers around the file bytes
TOO_LARGE = "檔案超過 10 MB 上限"


def _render(request: Request, repos: Repositories, user: User, q: str, status_code: int = 200, **extra):
    items = catalog.search_items(repos, q, limit=LIST_LIMIT)
    return templates.TemplateResponse(
        request,
        "items.html",
        {"user": user, "items": items, "q": q, **extra},
        status_code=status_code,
    )


@router.get("/items")
def items_page(
    request: Request,
    q: str = "",
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    return _render(request, Repositories(session), user, q.strip())


async def _limited_stream(request: Request):
    """The request body, aborted as soon as it passes the cap (plus multipart framing)."""
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > catalog.MAX_UPLOAD_BYTES + MULTIPART_OVERHEAD:
            raise ReportFormatError(TOO_LARGE)
        yield chunk


async def _read_upload(request: Request) -> tuple[bytes, str] | None:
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


@router.post("/items/import")
async def import_report(
    request: Request,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    repos = Repositories(session)
    try:
        upload = await _read_upload(request)
        if upload is None:
            return _render(request, repos, user, "", status_code=422, error="請選擇要上傳的檔案")
        rows = catalog.parse_ec_report(*upload)
    except ReportFormatError as e:
        return _render(request, repos, user, "", status_code=400, error=str(e))
    created, updated = catalog.import_items(repos, rows)
    return _render(request, repos, user, "", result=(created, updated))
