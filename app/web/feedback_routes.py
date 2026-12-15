"""「這裡不符合實際」: the clerk tells the researcher what differs from the real work, from any screen."""

from urllib.parse import parse_qsl, quote

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.models import User
from app.photos import PhotoStoreError
from app.repositories import Repositories
from app.services import evidence
from app.services.errors import InvalidInput, PhotoTooLarge
from app.web.templating import templates
from app.web.upload import MAX_FIELD_BYTES, read_upload

router = APIRouter()

FIELDS = ("screen", "text")
# Two short fields; generous for percent-encoding.
MAX_URLENCODED_BYTES = 4 * MAX_FIELD_BYTES


def _content_length(request: Request) -> int | None:
    value = request.headers.get("content-length", "")
    return int(value) if value.isascii() and value.isdigit() and len(value) <= 12 else None


async def _read_urlencoded(request: Request) -> dict[str, str]:
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > MAX_URLENCODED_BYTES:
            raise InvalidInput("欄位內容過長")
    try:
        pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True, max_num_fields=10, strict_parsing=bool(body))
    except ValueError:
        raise InvalidInput("上傳格式錯誤") from None
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise InvalidInput("上傳格式錯誤")
    return {name: fields[name] for name in FIELDS if name in fields}


def form_page(request: Request, user: User, screen: str, *, text: str = "", error: str | None = None, sent: bool = False, status_code: int = 200):
    return templates.TemplateResponse(
        request,
        "feedback.html",
        {"user": user, "screen": evidence.screen_or_home(screen), "text": text, "error": error, "sent": sent},
        status_code=status_code,
    )


@router.get("/feedback")
def feedback_form(request: Request, screen: str = "", sent: str = "", user: User = Depends(current_user)):
    return form_page(request, user, screen, sent=sent == "1")


@router.post("/feedback")
async def send_feedback(
    request: Request,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    """Text and screen are required; one photo is optional and takes the same checks as a document photo."""
    repos = Repositories(session)
    fields: dict[str, str] = {}
    try:
        content_type = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        photo = None
        if content_type == "application/x-www-form-urlencoded":
            fields = await _read_urlencoded(request)
        else:
            upload = await read_upload(request.headers.get("content-type"), _content_length(request), request.stream(), FIELDS)
            fields = upload.fields
            if len(upload.files) > 1:
                raise InvalidInput("回報最多附一張照片")
            photo = upload.files[0] if upload.files else None
        await run_in_threadpool(
            evidence.submit_feedback,
            repos,
            user,
            fields.get("screen", ""),
            fields.get("text", ""),
            store=request.app.state.photo_store,
            photo=photo,
        )
    except (InvalidInput, PhotoTooLarge, PhotoStoreError) as e:
        repos.rollback()
        status = 413 if isinstance(e, PhotoTooLarge) else 502 if isinstance(e, PhotoStoreError) else 400
        return form_page(request, user, fields.get("screen", ""), text=fields.get("text", ""), error=str(e), status_code=status)
    screen = evidence.screen_or_home(fields.get("screen"))
    return RedirectResponse(f"/feedback?sent=1&screen={quote(screen, safe='')}", status_code=303)
