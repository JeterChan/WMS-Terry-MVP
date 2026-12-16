"""Photos on loan and return documents (the business-operation seam, with a real local store)."""

import pytest

from app.photos import LocalPhotoStore, PhotoStoreError
from app.services import documents, loans, photos, returns
from app.services.errors import AlreadySubmitted, InvalidInput, NotFound, PhotoTooLarge

from test_svc_loans import COMPANY, tray_s1  # noqa: F401  (tray_s1 is a fixture)

HOSPITAL = "林口長庚"
JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"j" * 40
PNG = b"\x89PNG\r\n\x1a\n" + b"p" * 40
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"w" * 40
HEIC = b"\x00\x00\x00\x18ftypheic\x00\x00\x00\x00" + b"h" * 40


@pytest.fixture
def store(tmp_path):
    return LocalPhotoStore(tmp_path / "photos")


@pytest.fixture
def loan(repos, user, tray_s1):
    return loans.start_loan(repos, COMPANY, HOSPITAL, "S1", user)


def stored(store):
    return sorted(p.name for p in store.directory.iterdir()) if store.directory.exists() else []


def test_photos_attached_to_a_loan_come_back_with_their_bytes_and_type(repos, user, store, loan):
    photos.attach_photos(repos, store, loan, [JPEG, PNG], user)
    views = photos.photo_views(repos, store, loan)
    assert len(views) == 2
    assert {photos.open_photo(repos, store, v.key).content_type for v in views} == {"image/jpeg", "image/png"}
    by_type = {photos.open_photo(repos, store, v.key).content_type: photos.open_photo(repos, store, v.key).data for v in views}
    assert by_type == {"image/jpeg": JPEG, "image/png": PNG}
    assert all(v.url == f"/photos/{v.key}" for v in views)


def test_a_return_takes_photos_too_and_a_loan_without_photos_is_fine(repos, user, store, loan):
    loans.submit_loan(repos, loan, user)  # no photo: optional
    assert photos.photo_views(repos, store, loan) == []
    ret = returns.start_return(repos, loan.id, user)
    photos.attach_photos(repos, store, ret, [WEBP], user)
    assert len(photos.photo_views(repos, store, ret)) == 1
    assert photos.photo_views(repos, store, loan) == []  # the loan's own photos stay separate


@pytest.mark.parametrize("data,content_type", [(JPEG, "image/jpeg"), (PNG, "image/png"), (WEBP, "image/webp"), (HEIC, "image/heic")])
def test_the_type_comes_from_the_bytes_not_from_anything_the_client_says(repos, user, store, loan, data, content_type):
    [photo] = photos.attach_photos(repos, store, loan, [data], user)
    assert photos.open_photo(repos, store, photo.key).content_type == content_type


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"GIF89a" + b"x" * 30,
        b"<html><script>alert(1)</script></html>",
        b"<svg xmlns='http://www.w3.org/2000/svg'/>",
        b"MZ" + b"\x00" * 40,
        b"%PDF-1.7 " + b"x" * 30,
        b"\xff\xd8",  # a JPEG signature cut short
        b"RIFF\x24\x00\x00\x00WAVEfmt " + b"x" * 30,  # RIFF but not WebP
        b"\x00\x00\x00\x18ftypmp42" + b"x" * 30,  # an MP4, not a HEIC
    ],
)
def test_bytes_that_are_not_a_supported_image_are_refused_and_nothing_is_stored(repos, user, store, loan, data):
    with pytest.raises(InvalidInput):
        photos.attach_photos(repos, store, loan, [data], user)
    assert stored(store) == [] and photos.photo_views(repos, store, loan) == []


def test_a_photo_over_10_mb_is_refused_and_exactly_10_mb_is_taken(repos, user, store, loan):
    limit = photos.MAX_PHOTO_BYTES
    assert limit == 10 * 1024 * 1024
    with pytest.raises(PhotoTooLarge):
        photos.attach_photos(repos, store, loan, [JPEG + b"x" * (limit - len(JPEG) + 1)], user)
    assert stored(store) == []
    photos.attach_photos(repos, store, loan, [JPEG + b"x" * (limit - len(JPEG))], user)
    assert len(stored(store)) == 1


def test_one_bad_file_refuses_the_whole_upload(repos, user, store, loan):
    with pytest.raises(InvalidInput):
        photos.attach_photos(repos, store, loan, [JPEG, b"not an image"], user)
    assert stored(store) == [] and photos.photo_views(repos, store, loan) == []


def test_an_upload_with_no_file_is_refused(repos, user, store, loan):
    with pytest.raises(InvalidInput):
        photos.attach_photos(repos, store, loan, [], user)


def test_only_loans_and_returns_take_photos(repos, user, store, tray_s1):
    inbound = documents.create_inbound(repos, "冠亞倉", None, user)
    with pytest.raises(InvalidInput):
        photos.attach_photos(repos, store, inbound, [JPEG], user)
    assert stored(store) == []


def test_a_submitted_document_takes_no_more_photos(repos, user, store, loan):
    photos.attach_photos(repos, store, loan, [JPEG], user)
    loans.submit_loan(repos, loan, user)
    with pytest.raises(AlreadySubmitted):
        photos.attach_photos(repos, store, loan, [PNG], user)
    assert len(stored(store)) == 1  # the refused upload left no file behind
    assert len(photos.photo_views(repos, store, loan)) == 1  # the earlier photo is kept for the return page


def test_a_document_holds_at_most_20_photos(repos, user, store, loan):
    for _ in range(4):
        photos.attach_photos(repos, store, loan, [JPEG] * 5, user)
    with pytest.raises(InvalidInput):
        photos.attach_photos(repos, store, loan, [JPEG], user)
    assert len(stored(store)) == 20


def test_a_store_that_fails_midway_leaves_no_file_and_no_row(repos, user, store, loan):
    class Flaky:
        def __init__(self, inner):
            self.inner, self.calls = inner, 0

        def __getattr__(self, name):
            return getattr(self.inner, name)

        def save(self, data, ext):
            self.calls += 1
            if self.calls == 2:
                raise PhotoStoreError("照片儲存失敗")
            return self.inner.save(data, ext)

    with pytest.raises(PhotoStoreError):
        photos.attach_photos(repos, Flaky(store), loan, [JPEG, PNG], user)
    assert stored(store) == [] and photos.photo_views(repos, store, loan) == []


def test_a_signing_failure_hides_the_address_but_still_lists_the_photo(repos, user, store, loan):
    photos.attach_photos(repos, store, loan, [JPEG], user)

    class Down:
        def url(self, key):
            raise PhotoStoreError("down")

    [view] = photos.photo_views(repos, Down(), loan)
    assert view.url is None


def test_open_photo_only_serves_photos_that_belong_to_a_document(repos, user, store, loan):
    stray = store.save(JPEG, "jpg")  # in the store but never attached
    for key in (stray, "../etc/passwd", "x", "0" * 32 + ".jpg"):
        with pytest.raises(NotFound):
            photos.open_photo(repos, store, key)


def test_photos_remember_who_uploaded_them(repos, user, store, loan):
    [photo] = photos.attach_photos(repos, store, loan, [JPEG], user)
    assert (photo.document_id, photo.uploaded_by) == (loan.id, user.id)
