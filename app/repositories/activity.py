from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ActivityLog, Feedback, User


class ActivityRepo:
    """The activity log and the 「這裡不符合實際」 feedback: both are only ever added to."""

    def __init__(self, session: Session):
        self.session = session

    def log(self, user_id: int, method: str, path: str, status_code: int) -> ActivityLog:
        entry = ActivityLog(user_id=user_id, method=method, path=path, status_code=status_code)
        self.session.add(entry)
        self.session.flush()
        return entry

    def list_activity(self) -> list[ActivityLog]:
        return list(self.session.scalars(select(ActivityLog).order_by(ActivityLog.id)))

    def add_feedback(self, user_id: int, screen: str, text: str, photo_key: str | None) -> Feedback:
        entry = Feedback(user_id=user_id, screen=screen, text=text, photo_key=photo_key)
        self.session.add(entry)
        self.session.flush()
        return entry

    def list_feedback(self) -> list[Feedback]:
        return list(self.session.scalars(select(Feedback).order_by(Feedback.id)))

    def recent_feedback(self, user_id: int, screen: str, text: str, since: datetime) -> Feedback | None:
        """The user's own identical feedback on this screen since `since`, if any (a double click)."""
        stmt = (
            select(Feedback)
            .where(Feedback.user_id == user_id, Feedback.screen == screen, Feedback.text == text, Feedback.at >= since)
            .order_by(Feedback.id.desc())
            .limit(1)
        )
        return self.session.scalars(stmt).first()

    def has_feedback_photo(self, key: str) -> bool:
        return self.session.scalars(select(Feedback.id).where(Feedback.photo_key == key).limit(1)).first() is not None
