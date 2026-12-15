from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from app.auth import current_user
from app.db import get_session
from app.models import User
from app.repositories import Repositories
from app.services import inventory
from app.web.templating import templates

router = APIRouter()


@router.get("/warehouses")
def warehouse_index(
    request: Request, user: User = Depends(current_user), session: Session = Depends(get_session)
):
    companies = inventory.warehouses(Repositories(session), "company")
    return templates.TemplateResponse(request, "warehouses.html", {"user": user, "warehouses": companies})


@router.get("/warehouses/{code}")
def warehouse_content(
    request: Request,
    code: str,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
):
    rows = inventory.company_warehouse_content(Repositories(session), code)
    return templates.TemplateResponse(
        request, "warehouse.html", {"user": user, "code": code, "rows": rows}
    )
