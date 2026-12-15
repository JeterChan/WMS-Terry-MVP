"""PhotoStore adapters: the local directory and Supabase Storage (against a fake HTTP transport)."""

import json

import httpx
import pytest

from app.photos import LocalPhotoStore, PhotoStoreError, SupabasePhotoStore

JPEG = b"\xff\xd8\xff\xe0" + b"x" * 20


def test_local_store_round_trip(tmp_path):
    store = LocalPhotoStore(tmp_path / "photos")
    key = store.save(JPEG, "jpg")
    assert key.endswith(".jpg") and "/" not in key and ".." not in key
    assert store.read(key) == JPEG
    assert store.url(key) == f"/photos/{key}"
    assert [p.name for p in (tmp_path / "photos").iterdir()] == [key]


def test_local_store_makes_a_fresh_key_each_time(tmp_path):
    store = LocalPhotoStore(tmp_path)
    assert store.save(JPEG, "jpg") != store.save(JPEG, "jpg")


def test_local_store_delete_removes_the_file(tmp_path):
    store = LocalPhotoStore(tmp_path)
    key = store.save(JPEG, "jpg")
    store.delete(key)
    assert store.read(key) is None
    store.delete(key)  # deleting twice is harmless


@pytest.mark.parametrize(
    "key", ["../x.jpg", "..", "a/b.jpg", "/etc/passwd", "x.jpg\x00", "", "abc.exe", "A" * 32 + ".jpg", "a" * 32 + ".JPG"]
)
def test_local_store_refuses_keys_that_are_not_its_own(tmp_path, key):
    store = LocalPhotoStore(tmp_path)
    assert store.read(key) is None
    store.delete(key)  # no error, nothing outside the directory is touched
    with pytest.raises(PhotoStoreError):
        store.url(key)


def test_local_store_never_reads_outside_its_directory(tmp_path):
    (tmp_path / "secret.jpg").write_bytes(JPEG)
    store = LocalPhotoStore(tmp_path / "photos")
    assert store.read("../secret.jpg") is None


def test_local_store_refuses_an_unknown_extension(tmp_path):
    with pytest.raises(PhotoStoreError):
        LocalPhotoStore(tmp_path).save(JPEG, "../../evil")


# --- Supabase Storage, against a fake transport (the real service is never called) -------------

SERVICE_KEY = "service-key-secret"


class FakeSupabase:
    """Just enough of the Storage API: upload, authenticated download, sign, delete."""

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.requests: list[httpx.Request] = []
        self.fail_with: int | None = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.headers.get("authorization") != f"Bearer {SERVICE_KEY}":
            return httpx.Response(401, json={"message": "no"})
        if self.fail_with:
            return httpx.Response(self.fail_with, text="boom " + SERVICE_KEY)
        path = request.url.path
        prefix = "/storage/v1/object/"
        assert path.startswith(prefix)
        rest = path[len(prefix):]
        if request.method == "POST" and rest.startswith("sign/"):
            bucket_key = rest[len("sign/"):]
            assert json.loads(request.content) == {"expiresIn": 3600}
            return httpx.Response(200, json={"signedURL": f"/object/sign/{bucket_key}?token=T0KEN"})
        if request.method == "POST":
            self.objects[rest] = request.content
            return httpx.Response(200, json={"Key": rest})
        if request.method == "GET" and rest.startswith("authenticated/"):
            data = self.objects.get(rest[len("authenticated/"):])
            return httpx.Response(200, content=data) if data is not None else httpx.Response(404, json={})
        if request.method == "DELETE":
            self.objects.pop(rest, None)
            return httpx.Response(200, json={})
        return httpx.Response(405)


@pytest.fixture
def fake():
    return FakeSupabase()


@pytest.fixture
def supa(fake):
    client = httpx.Client(transport=httpx.MockTransport(fake.handler))
    return SupabasePhotoStore("https://proj.supabase.co/", SERVICE_KEY, "photos", client=client)


def test_supabase_store_round_trip(supa, fake):
    key = supa.save(JPEG, "jpg")
    assert fake.objects == {f"photos/{key}": JPEG}
    upload = fake.requests[0]
    assert upload.headers["content-type"] == "image/jpeg"
    assert supa.read(key) == JPEG


def test_supabase_url_is_a_signed_url(supa):
    key = supa.save(JPEG, "jpg")
    assert supa.url(key) == f"https://proj.supabase.co/storage/v1/object/sign/photos/{key}?token=T0KEN"


def test_supabase_delete_and_missing_read(supa, fake):
    key = supa.save(JPEG, "png")
    supa.delete(key)
    assert fake.objects == {}
    assert supa.read(key) is None


def test_supabase_refuses_keys_that_are_not_its_own(supa, fake):
    with pytest.raises(PhotoStoreError):
        supa.url("../other-bucket/x.jpg")
    assert supa.read("../other-bucket/x.jpg") is None
    supa.delete("../other-bucket/x.jpg")
    assert fake.requests == []


@pytest.mark.parametrize("op", ["save", "url", "read", "delete"])
def test_supabase_failures_become_store_errors_without_secrets(supa, fake, op):
    key = supa.save(JPEG, "jpg")
    fake.fail_with = 500
    call = {
        "save": lambda: supa.save(JPEG, "jpg"),
        "url": lambda: supa.url(key),
        "read": lambda: supa.read(key),
        "delete": lambda: supa.delete(key),
    }[op]
    with pytest.raises(PhotoStoreError) as e:
        call()
    assert SERVICE_KEY not in str(e.value) and "boom" not in str(e.value)


def test_supabase_unreachable_becomes_a_store_error():
    def refuse(request):
        raise httpx.ConnectError("down")

    store = SupabasePhotoStore(
        "https://proj.supabase.co", SERVICE_KEY, "photos", client=httpx.Client(transport=httpx.MockTransport(refuse))
    )
    with pytest.raises(PhotoStoreError):
        store.save(JPEG, "jpg")


# --- choosing the store from settings ---------------------------------------------------------


def test_the_backend_setting_picks_the_store(tmp_path):
    from app.config import Settings
    from app.photos import get_photo_store

    local = get_photo_store(Settings(photo_backend="local", photo_dir=str(tmp_path / "p")))
    assert isinstance(local, LocalPhotoStore) and local.directory == tmp_path / "p"
    remote = get_photo_store(
        Settings(photo_backend="supabase", supabase_url="https://x.supabase.co", supabase_service_key="k", supabase_bucket="b")
    )
    assert isinstance(remote, SupabasePhotoStore)


@pytest.mark.parametrize("missing", ["supabase_url", "supabase_service_key"])
def test_the_supabase_backend_refuses_to_start_without_its_settings(missing):
    from app.config import Settings
    from app.main import create_app

    values = {"supabase_url": "https://x.supabase.co", "supabase_service_key": "k-secret-value", "supabase_bucket": "b"}
    values[missing] = ""
    with pytest.raises(RuntimeError) as e:
        create_app(Settings(secret_key="test-secret", photo_backend="supabase", **values))
    assert "k-secret-value" not in str(e.value)


def test_the_app_serves_photos_from_the_configured_store(tmp_path):
    from app.config import Settings
    from app.main import create_app

    app = create_app(Settings(secret_key="test-secret", photo_dir=str(tmp_path / "ph")))
    assert isinstance(app.state.photo_store, LocalPhotoStore) and app.state.photo_store.directory == tmp_path / "ph"


@pytest.mark.parametrize("signed", [None, "", 5, True, ["/x"], {"a": 1}])
def test_a_signing_answer_without_a_usable_address_is_a_store_error(signed):
    def answer(request):
        return httpx.Response(200, json={"signedURL": signed})

    store = SupabasePhotoStore(
        "https://proj.supabase.co", SERVICE_KEY, "photos", client=httpx.Client(transport=httpx.MockTransport(answer))
    )
    with pytest.raises(PhotoStoreError):
        store.url("a" * 32 + ".jpg")


def test_production_refuses_to_keep_photos_on_the_local_disk(tmp_path):
    from app.config import Settings
    from app.main import create_app

    key = "k" * 40
    with pytest.raises(RuntimeError):
        create_app(Settings(env="prod", secret_key=key, photo_backend="local"))
    create_app(
        Settings(
            env="prod", secret_key=key, photo_backend="supabase", supabase_url="https://x.supabase.co", supabase_service_key="k"
        )
    )
    create_app(Settings(env="dev", secret_key="dev", photo_backend="local", photo_dir=str(tmp_path)))
