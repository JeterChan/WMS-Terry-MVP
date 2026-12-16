from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models import User


class UserRepo:
    def __init__(self, session: Session):
        self.session = session

    def get(self, user_id: int) -> User | None:
        return self.session.get(User, user_id)

    def get_by_username(self, username: str) -> User | None:
        return self.session.scalar(select(User).where(User.username == username))

    def bump_session_version(self, user_id: int) -> None:
        user = self.get(user_id)
        if user is not None:
            user.session_version += 1
            self.session.flush()

    def add(self, username: str, display_name: str, password_hash: str) -> User:
        user = User(username=username, display_name=display_name, password_hash=password_hash)
        self.session.add(user)
        self.session.flush()
        return user

    def lock(self, user_id: int) -> None:
        """Take the user's lock until the transaction ends, so this user's writes queue up one behind another.

        A no-op UPDATE of the row: a row lock on PostgreSQL, the write lock on SQLite.
        """
        self.session.execute(
            update(User).where(User.id == user_id).values(id=User.id).execution_options(synchronize_session=False)
        )
