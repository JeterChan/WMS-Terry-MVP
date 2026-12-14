from app.auth import hash_password, verify_password


def test_password_hash_verifies_and_differs_from_plaintext():
    hashed = hash_password("pw")
    assert hashed != "pw" and "pw" not in hashed
    assert verify_password("pw", hashed)
    assert not verify_password("wrong", hashed)


def test_same_password_gets_different_salt():
    assert hash_password("pw") != hash_password("pw")


def test_verify_rejects_malformed_hash():
    assert not verify_password("pw", "not-a-hash")
