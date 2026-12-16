"""The activity log: one entry for every request a logged-in user makes (not static files or photos).

Writing the log must never get in the way of the page: the user lookup and the write are guarded,
and a failure is dropped (with a one-line warning that names no request data).
"""

import logging
from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool

from app.auth import SESSION_KEY, session_user
from app.db import get_session
from app.repositories import Repositories
from app.services import evidence

logger = logging.getLogger(__name__)

# Served to anyone with the page or to a logged-in user as bytes: no evidence in knowing they were fetched.
EXCLUDED_PREFIXES = ("/static", "/photos")


def is_excluded(path: str) -> bool:
    return any(path == prefix or path.startswith(prefix + "/") for prefix in EXCLUDED_PREFIXES)


def _with_repos(app: FastAPI, work: Callable[[Repositories], Any]) -> Any:
    """Run `work` with repositories on a fresh session (the same provider the pages use)."""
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


def resolve_user_id(app: FastAPI, request: Request) -> int | None:
    """The id of the user this request's cookie is valid for right now, or None for a visitor."""
    return _with_repos(app, lambda repos: getattr(session_user(request, repos), "id", None))


async def _record(app: FastAPI, user_id: int, method: str, path: str, status_code: int) -> None:
    try:
        await run_in_threadpool(
            _with_repos, app, lambda repos: evidence.log_request(repos, user_id, method, path, status_code)
        )
    except Exception as e:
        logger.warning("activity log entry dropped (%s)", type(e).__name__)


class ActivityMiddleware:
    """Note who asked for what and the status it got, once the page has been fully answered.

    This is a plain ASGI middleware (not `@app.middleware("http")`) on purpose: it writes the entry
    only after the inner app has returned, i.e. after the page's own database session is released.
    Writing while the page still held its connection would need a second connection per request,
    and a burst of requests could then wait on each other for the last free connections.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        path = scope["path"]
        # Nothing is looked up for static files, photos or visitors without a session cookie.
        if is_excluded(path) or request.session.get(SESSION_KEY) is None:
            return await self.app(scope, receive, send)
        try:
            # Decided on arrival: a logout revokes the session while the request is being served.
            user_id = await run_in_threadpool(resolve_user_id, request.app, request)
        except Exception as e:
            logger.warning("activity log user lookup failed (%s)", type(e).__name__)
            user_id = None
        if user_id is None:
            return await self.app(scope, receive, send)

        status: list[int] = []

        async def send_and_note(message):
            if message["type"] == "http.response.start":
                status.append(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_and_note)
        except Exception:
            await _record(request.app, user_id, request.method, path, status[0] if status else 500)
            raise
        await _record(request.app, user_id, request.method, path, status[0] if status else 500)
