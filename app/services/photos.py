"""Photos (照片) on loan and return documents.

Taking photos is optional and only possible while the document is a draft: a submitted document is
locked ("送出後不能再改"), and what the clerk photographs is the tray as it leaves or comes back,
before the document is sent. Photos stay attached after the submit, and the return page shows the
loan's photos next to the return's own.

What the bytes are is decided here by their first bytes (magic numbers); the file name and content
type the browser sends are never looked at, never stored, and never part of a storage key. EXIF
metadata inside the image is left untouched (no image library is used); photos are served only to
logged-in users, with the sniffed type and `nosniff`.
"""

from dataclasses import dataclass

from app.models import Document, Photo, User
from app.photos import PhotoStore, PhotoStoreError, content_type_of, valid_key
from app.repositories import Repositories
from app.services import documents
from app.services.errors import AlreadySubmitted, InvalidInput, NotFound, PhotoTooLarge

MAX_PHOTO_BYTES = 10 * 1024 * 1024
MAX_PHOTOS_PER_DOCUMENT = 20
PHOTO_KINDS = ("loan", "return")

_HEIC_BRANDS = {b"heic", b"heix", b"heim", b"heis", b"hevc", b"hevx", b"mif1", b"msf1", b"heif"}


@dataclass(frozen=True)
class PhotoView:
    id: int
    key: str
    url: str | None  # None when the store could not give an address right now


@dataclass(frozen=True)
class StoredPhoto:
    data: bytes
    content_type: str


def detect_extension(data: bytes) -> str:
    """The storage extension (jpg, png, webp, heic) the bytes really are; anything else is refused."""
    if len(data) > MAX_PHOTO_BYTES:
        raise PhotoTooLarge("照片不可超過 10 MB")
    if data[:3] == b"\xff\xd8\xff":
        return "jpg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[4:8] == b"ftyp" and data[8:12] in _HEIC_BRANDS:
        return "heic"
    raise InvalidInput("只能上傳 JPEG、PNG、WebP 或 HEIC 照片")


def _require_photo_document(doc: Document) -> None:
    if doc.kind not in PHOTO_KINDS:
        raise InvalidInput("只有借出單與退回單可以上傳照片")


def _too_many() -> InvalidInput:
    return InvalidInput(f"每張單據最多 {MAX_PHOTOS_PER_DOCUMENT} 張照片")


def attach_photos(
    repos: Repositories, store: PhotoStore, doc: Document, files: list[bytes], user: User
) -> list[Photo]:
    """Add photos to a draft loan or return, all or none.

    Every file is checked first; the bytes go to the store before the document is locked (so a slow
    upload never holds the lock); then, under the document lock, the rows are added. A refusal at any
    point removes the files already stored.
    """
    _require_photo_document(doc)
    if doc.status != "draft":
        raise AlreadySubmitted("草稿已丟棄，不能再上傳照片" if doc.status == "discarded" else "單據已送出，不能再上傳照片")
    if not files:
        raise InvalidInput("請選擇要上傳的照片")
    doc_id, user_id = doc.id, user.id
    if repos.photos.count_for(doc_id) + len(files) > MAX_PHOTOS_PER_DOCUMENT:
        raise _too_many()
    extensions = [detect_extension(data) for data in files]
    keys: list[str] = []
    try:
        for data, ext in zip(files, extensions):
            keys.append(store.save(data, ext))
        documents.lock_draft(repos, doc)
        if repos.photos.count_for(doc_id) + len(keys) > MAX_PHOTOS_PER_DOCUMENT:
            repos.rollback()
            raise _too_many()
        added = [repos.photos.add(doc_id, key, user_id) for key in keys]
        repos.commit()
    except BaseException:
        repos.rollback()
        for key in keys:
            try:
                store.delete(key)
            except PhotoStoreError:
                pass  # an orphan file is harmless; the original error is the one to report
        raise
    return added


def photo_views(repos: Repositories, store: PhotoStore, doc: Document) -> list[PhotoView]:
    """The document's photos with the address to show each from (None when the store cannot sign one)."""
    views = []
    for photo in repos.photos.for_document(doc.id):
        try:
            url = store.url(photo.key)
        except PhotoStoreError:
            url = None
        views.append(PhotoView(photo.id, photo.key, url))
    return views


def open_photo(repos: Repositories, store: PhotoStore, key: str) -> StoredPhoto:
    """The bytes of a photo that belongs to a document or a feedback report; NotFound for any other key."""
    content_type = content_type_of(key)
    if (
        not valid_key(key)
        or content_type is None
        or (repos.photos.by_key(key) is None and not repos.activity.has_feedback_photo(key))
    ):
        raise NotFound("找不到照片")
    data = store.read(key)
    if data is None:
        raise NotFound("找不到照片")
    return StoredPhoto(data, content_type)
