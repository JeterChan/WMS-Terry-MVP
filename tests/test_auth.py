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


def test_cli_create_user_makes_an_account_that_can_log_in(session, repos):
    from app.auth import main
    from app.services.accounts import authenticate

    answers = iter(["s3cret", "s3cret"])
    code = main(
        ["create-user", "bob", "Bob Chen"],
        session=session,
        read_password=lambda prompt: next(answers),
    )
    assert code == 0
    assert authenticate(repos, "bob", "s3cret") is not None


def test_cli_rejects_mismatched_confirmation_and_creates_nothing(session, repos):
    from app.auth import main

    answers = iter(["one", "two"])
    code = main(
        ["create-user", "bob", "Bob"],
        session=session,
        read_password=lambda prompt: next(answers),
    )
    assert code != 0
    assert repos.users.get_by_username("bob") is None
