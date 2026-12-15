"""Photo pages: the serving route, and the upload route a document kind adds under its own prefix."""

from collections.abc import Callable

from fastapi import APIRouter, Depends, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.models import Document, User
from app.photos import PhotoStoreError
from app.repositories import Repositories
from app.services import documents, photos
from app.services.errors import PhotoTooLarge
from app.web.document_flow import HANDLED, DocId, status_of
from app.web.upload import read_photo_files

router = APIRouter()

# What the upload route answers with when the photos are refused: (status code, message).
EXTRA_STATUS = {PhotoTooLarge: 413, PhotoStoreError: 502}
REFUSED = HANDLED + tuple(EXTRA_STATUS)


def refusal_status(exc: Exception) -> int:
    for cls, code in EXTRA_STATUS.items():
        if isinstance(exc, cls):
            return code
    return status_of(exc)


@router.get("/photos/{key}")
def serve_photo(key: str, request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)):
    """A stored photo to a logged-in user: the type comes from our own key, never from the upload."""
    try:
        photo = photos.open_photo(Repositories(session), request.app.state.photo_store, key)
    except PhotoStoreError as e:
        return Response(str(e), status_code=502, media_type="text/plain; charset=utf-8")
    return Response(
        photo.data,
        media_type=photo.content_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
            "Cache-Control": "private, max-age=86400",
            "Content-Disposition": "inline",
        },
    )


def _content_length(request: Request) -> int | None:
    value = request.headers.get("content-length", "")
    return int(value) if value.isascii() and value.isdigit() and len(value) <= 12 else None


def add_photo_upload_route(
    target: APIRouter,
    prefix: str,
    kind: str,
    refuse: Callable[[Request, Repositories, User, Document, int, str], Response],
) -> None:
    """Register `POST {prefix}/{id}/photos`; `refuse(request, repos, user, doc, status, message)` shows a refusal."""

    @target.post(prefix + "/{doc_id}/photos")
    async def upload_photos(
        request: Request,
        doc_id: DocId,
        user: User = Depends(current_user),
        session: Session = Depends(get_session),
    ):
        repos = Repositories(session)
        doc = await run_in_threadpool(documents.get_document, repos, doc_id, kind)

        def fail(e: Exception) -> Response:
            return refuse(request, repos, user, doc, refusal_status(e), str(e))

        try:
            files = await read_photo_files(request.headers.get("content-type"), _content_length(request), request.stream())
            await run_in_threadpool(photos.attach_photos, repos, request.app.state.photo_store, doc, files, user)
        except REFUSED as e:
            repos.rollback()
            return await run_in_threadpool(fail, e)
        return RedirectResponse(f"{prefix}/{doc.id}", status_code=303)
