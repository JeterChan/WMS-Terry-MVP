from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Photo


class PhotoRepo:
    def __init__(self, session: Session):
        self.session = session

    def add(self, document_id: int, key: str, user_id: int) -> Photo:
        photo = Photo(document_id=document_id, key=key, uploaded_by=user_id)
        self.session.add(photo)
        self.session.flush()
        return photo

    def for_document(self, document_id: int) -> list[Photo]:
        return list(self.session.scalars(select(Photo).where(Photo.document_id == document_id).order_by(Photo.id)))

    def count_for(self, document_id: int) -> int:
        return self.session.scalar(select(func.count()).select_from(Photo).where(Photo.document_id == document_id)) or 0

    def by_key(self, key: str) -> Photo | None:
        return self.session.scalars(select(Photo).where(Photo.key == key).limit(1)).first()
