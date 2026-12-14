from app.auth import hash_password, verify_password
from app.models import User
from app.repositories import Repositories
from app.services.errors import UsernameTaken

# Verified against when the username is unknown, so that unknown users cost
# the same scrypt time as wrong passwords (no user enumeration by timing).
DUMMY_HASH = hash_password("dummy-password")


def create_user(repos: Repositories, username: str, display_name: str, password: str) -> User:
    if repos.users.get_by_username(username) is not None:
        raise UsernameTaken(username)
    user = repos.users.add(username, display_name, hash_password(password))
    repos.commit()
    return user


def revoke_sessions(repos: Repositories, user_id: int) -> None:
    """Invalidate every session cookie issued to this user (used by logout)."""
    repos.users.bump_session_version(user_id)
    repos.commit()


def authenticate(repos: Repositories, username: str, password: str) -> User | None:
    user = repos.users.get_by_username(username)
    if user is None:
        verify_password(password, DUMMY_HASH)
        return None
    if not verify_password(password, user.password_hash):
        return None
    return user
