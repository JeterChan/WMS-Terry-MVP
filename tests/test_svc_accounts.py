import pytest

from app.services.accounts import authenticate, create_user
from app.services.errors import UsernameTaken


def test_authenticate_with_correct_password(repos, user_with_password):
    found = authenticate(repos, "alice", "pw")
    assert found is not None and found.id == user_with_password.id


def test_authenticate_wrong_password_or_unknown_user_is_none(repos, user_with_password):
    assert authenticate(repos, "alice", "nope") is None
    assert authenticate(repos, "ghost", "pw") is None


def test_password_is_stored_hashed(repos, user_with_password):
    assert user_with_password.password_hash != "pw"
    assert user_with_password.password_hash.startswith("scrypt$")


def test_duplicate_username_rejected(repos, user_with_password):
    with pytest.raises(UsernameTaken):
        create_user(repos, "alice", "Another Alice", "pw2")


def test_unknown_username_still_pays_the_password_hashing_cost(repos, monkeypatch):
    # Unknown users must take as long as wrong passwords (no user enumeration
    # through response timing), so a hash verification still happens.
    from app.services import accounts

    calls = []
    real = accounts.verify_password

    def counting(password, hashed):
        calls.append(password)
        return real(password, hashed)

    monkeypatch.setattr(accounts, "verify_password", counting)
    assert authenticate(repos, "ghost", "whatever") is None
    assert calls == ["whatever"]
