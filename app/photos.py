"""Photo storage: where uploaded photo bytes live (a local directory, or Supabase Storage).

A store never sees a client file name: `save` makes the key itself, a random hex name plus the
extension of the sniffed image type. Every method that takes a key first checks it has exactly that
shape, so no key can point outside the store (path traversal) or at someone else's object.
"""

import re
import secrets
from pathlib import Path
from typing import Protocol
from urllib.parse import quote

import httpx

# The image types a photo may have: extension -> content type.
CONTENT_TYPES = {
    "jpg": "image/jpeg",
    "png": "image/png",
    "webp": "image/webp",
    "heic": "image/heic",
}
_KEY = re.compile(r"[0-9a-f]{32}\.(" + "|".join(CONTENT_TYPES) + r")")


class PhotoStoreError(RuntimeError):
    """The photo storage could not do what was asked (message is shown to the user; never holds secrets)."""


class PhotoStore(Protocol):
    def save(self, data: bytes, ext: str) -> str:
        """Store the bytes under a new server-made key and return it."""

    def read(self, key: str) -> bytes | None:
        """The stored bytes, or None when there is no such photo."""

    def url(self, key: str) -> str:
        """An address the browser can load the photo from."""

    def delete(self, key: str) -> None:
        """Remove a photo; one that is already gone is not an error."""


def valid_key(key: str) -> bool:
    return _KEY.fullmatch(key) is not None


def content_type_of(key: str) -> str | None:
    """The content type a stored key stands for, or None when it is not one of our keys."""
    return CONTENT_TYPES[key.rsplit(".", 1)[1]] if valid_key(key) else None


def new_key(ext: str) -> str:
    if ext not in CONTENT_TYPES:
        raise PhotoStoreError("不支援的照片格式")
    return f"{secrets.token_hex(16)}.{ext}"


class LocalPhotoStore:
    """Files in one directory; created on the first save. Served to logged-in users by /photos/{key}."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)

    def _path(self, key: str) -> Path | None:
        return self.directory / key if valid_key(key) else None

    def save(self, data: bytes, ext: str) -> str:
        key = new_key(ext)
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            (self.directory / key).write_bytes(data)
        except OSError as e:
            raise PhotoStoreError("照片儲存失敗") from e
        return key

    def read(self, key: str) -> bytes | None:
        path = self._path(key)
        try:
            return path.read_bytes() if path is not None else None
        except OSError:
            return None

    def url(self, key: str) -> str:
        if not valid_key(key):
            raise PhotoStoreError("無效的照片代碼")
        return f"/photos/{key}"

    def delete(self, key: str) -> None:
        path = self._path(key)
        if path is not None:
            path.unlink(missing_ok=True)


class SupabasePhotoStore:
    """A private Supabase Storage bucket; the browser is given short-lived signed URLs.

    `client` is the HTTP client (tests pass one on a fake transport). The service key goes only into
    the Authorization header; no error message ever repeats a response body or a header.
    """

    SIGNED_URL_SECONDS = 3600

    def __init__(self, url: str, service_key: str, bucket: str, *, client: httpx.Client | None = None):
        self.base = url.rstrip("/") + "/storage/v1"
        self.bucket = quote(bucket, safe="")
        self._headers = {"Authorization": f"Bearer {service_key}", "apikey": service_key}
        self.client = client or httpx.Client(timeout=10.0)

    def _object(self, kind: str, key: str) -> str:
        return f"{self.base}/object/{kind}{self.bucket}/{key}"

    def _send(self, method: str, url: str, what: str, **kwargs) -> httpx.Response:
        try:
            response = self.client.request(method, url, headers={**self._headers, **kwargs.pop("headers", {})}, **kwargs)
        except httpx.HTTPError as e:
            raise PhotoStoreError(f"照片儲存服務無法連線（{what}）") from None
        return response

    def save(self, data: bytes, ext: str) -> str:
        key = new_key(ext)
        r = self._send(
            "POST", self._object("", key), "上傳", content=data, headers={"Content-Type": CONTENT_TYPES[ext]}
        )
        if r.status_code >= 300:
            raise PhotoStoreError(f"照片儲存服務回應 {r.status_code}（上傳）")
        return key

    def read(self, key: str) -> bytes | None:
        if not valid_key(key):
            return None
        r = self._send("GET", self._object("authenticated/", key), "讀取")
        if r.status_code in (400, 404):
            return None
        if r.status_code >= 300:
            raise PhotoStoreError(f"照片儲存服務回應 {r.status_code}（讀取）")
        return r.content

    def url(self, key: str) -> str:
        if not valid_key(key):
            raise PhotoStoreError("無效的照片代碼")
        r = self._send("POST", self._object("sign/", key), "簽名網址", json={"expiresIn": self.SIGNED_URL_SECONDS})
        if r.status_code >= 300:
            raise PhotoStoreError(f"照片儲存服務回應 {r.status_code}（簽名網址）")
        try:
            signed = r.json()["signedURL"]
        except (ValueError, KeyError, TypeError):
            signed = None
        if not isinstance(signed, str) or not signed:
            raise PhotoStoreError("照片儲存服務回應格式錯誤（簽名網址）")
        signed = signed if signed.startswith("/storage/v1") else "/storage/v1" + signed
        return self.base.removesuffix("/storage/v1") + signed

    def delete(self, key: str) -> None:
        if not valid_key(key):
            return
        r = self._send("DELETE", self._object("", key), "刪除")
        if r.status_code >= 300 and r.status_code != 404:
            raise PhotoStoreError(f"照片儲存服務回應 {r.status_code}（刪除）")


def get_photo_store(settings) -> PhotoStore:
    """The store the settings ask for. A Supabase backend without its URL and key is refused (never echoing them)."""
    if settings.photo_backend == "supabase":
        missing = [
            name.upper()
            for name in ("supabase_url", "supabase_service_key", "supabase_bucket")
            if not getattr(settings, name).strip()
        ]
        if missing:
            raise RuntimeError("PHOTO_BACKEND=supabase needs " + ", ".join(missing))
        return SupabasePhotoStore(settings.supabase_url, settings.supabase_service_key, settings.supabase_bucket)
    return LocalPhotoStore(settings.photo_dir)
