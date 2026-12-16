import hashlib
import hmac
import secrets

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.db import get_session
from app.models import User
from app.repositories import Repositories

_N, _R, _P = 2**14, 8, 1
_DKLEN = 32


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode(), salt=salt, n=n, r=r, p=p, dklen=_DKLEN, maxmem=64 * 1024 * 1024
    )


def hash_password(password: str) -> str:
    """scrypt with a random salt, stored as scrypt$n$r$p$salt$hash (hex)."""
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, _N, _R, _P)
    return f"scrypt${_N}${_R}${_P}${salt.hex()}${digest.hex()}"


def verify_password(password: str, hashed: str) -> bool:
    try:
        scheme, n, r, p, salt_hex, digest_hex = hashed.split("$")
        if scheme != "scrypt":
            return False
        expected = bytes.fromhex(digest_hex)
        actual = _scrypt(password, bytes.fromhex(salt_hex), int(n), int(r), int(p))
    except ValueError:
        return False
    return hmac.compare_digest(actual, expected)


# --- request-time authentication -------------------------------------------

SESSION_KEY = "user_id"
SESSION_VERSION_KEY = "session_version"


def session_user(request: Request, repos: Repositories) -> User | None:
    """The user this request's session cookie is currently valid for, if any."""
    user_id = request.session.get(SESSION_KEY)
    # A signed cookie only ever holds ids we issued; anything else (even a huge number) is a visitor.
    valid = type(user_id) is int and 0 < user_id < 2**63
    user = repos.users.get(user_id) if valid else None
    if user is None or request.session.get(SESSION_VERSION_KEY) != user.session_version:
        return None
    return user


def with_repos(app, work):
    """Run `work(repos)` on a fresh session from the same provider the pages use, then release it."""
    provider = app.dependency_overrides.get(get_session, get_session)
    sessions = provider()
    session = next(sessions)
    try:
        return work(Repositories(session))
    except BaseException:
        session.rollback()
        raise
    finally:
        sessions.close()


def optional_user(request: Request) -> User | None:
    """The logged-in user, or None for a visitor (never redirects): for screens shown to anyone."""
    if request.session.get(SESSION_KEY) is None:
        return None
    return with_repos(request.app, lambda repos: session_user(request, repos))


def current_user(request: Request, session: Session = Depends(get_session)) -> User:
    """Dependency for every page: anonymous requests go to the login page."""
    user = session_user(request, Repositories(session))
    if user is None:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return user


# --- command line: python -m app.auth create-user <username> <display_name> ---


def main(argv=None, *, session=None, read_password=None) -> int:
    import argparse
    import getpass
    import sys

    # Imported here: the accounts service itself depends on this module.
    from app.services import accounts
    from app.services.errors import UsernameTaken

    parser = argparse.ArgumentParser(prog="python -m app.auth")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-user", help="create an account (password asked interactively)")
    create.add_argument("username")
    create.add_argument("display_name")
    args = parser.parse_args(argv)

    read_password = read_password or getpass.getpass
    password = read_password("密碼: ")
    if password != read_password("再輸入一次密碼: "):
        print("兩次輸入的密碼不一致", file=sys.stderr)
        return 1
    if not password:
        print("密碼不可為空", file=sys.stderr)
        return 1

    own_session = session is None
    if own_session:
        from sqlalchemy.orm import Session

        from app.config import Settings
        from app.db import make_engine

        session = Session(make_engine(Settings().database_url))
    try:
        accounts.create_user(Repositories(session), args.username, args.display_name, password)
    except UsernameTaken:
        print(f"帳號 {args.username} 已存在", file=sys.stderr)
        return 1
    finally:
        if own_session:
            session.close()
    print(f"已建立帳號 {args.username}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
