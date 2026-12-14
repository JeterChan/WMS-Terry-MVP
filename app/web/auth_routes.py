from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.orm import Session

from app.auth import SESSION_KEY, SESSION_VERSION_KEY, current_user, session_user
from app.db import get_session
from app.models import User
from app.repositories import Repositories
from app.services import accounts
from app.web.templating import templates

router = APIRouter()


@router.get("/login")
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", {"user": None})


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    session: Session = Depends(get_session),
):
    user = accounts.authenticate(Repositories(session), username, password)
    if user is None:
        return templates.TemplateResponse(
            request,
            "login.html",
            {"user": None, "username": username, "error": "帳號或密碼錯誤"},
        )
    request.session[SESSION_KEY] = user.id
    request.session[SESSION_VERSION_KEY] = user.session_version
    return RedirectResponse("/", status_code=303)


@router.post("/logout")
def logout(request: Request, session: Session = Depends(get_session)):
    repos = Repositories(session)
    user = session_user(request, repos)
    if user is not None:  # a stale cookie must not end the user's current session
        accounts.revoke_sessions(repos, user.id)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/")
def home(request: Request, user: User = Depends(current_user)):
    return templates.TemplateResponse(request, "home.html", {"user": user})
