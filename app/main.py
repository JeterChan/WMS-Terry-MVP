from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import PlainTextResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.sessions import SessionMiddleware

from app.auth import optional_user
from app.config import Settings
from app.photos import get_photo_store
from app.services.errors import NotFound
from app.web import (
    auth_routes,
    baseline_routes,
    exchange_routes,
    export_routes,
    feedback_routes,
    health_routes,
    inbound_routes,
    items_routes,
    loan_routes,
    lot_routes,
    photo_routes,
    reconcile_routes,
    return_routes,
    tray_routes,
    warehouse_routes,
)
from app.web.activity import ActivityMiddleware
from app.web.templating import templates

BASE_DIR = Path(__file__).parent
UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


async def check_origin(request: Request, call_next):
    """CSRF guard: state-changing requests must come from our own origin."""
    if request.method in UNSAFE_METHODS:
        claimed = request.headers.get("origin") or request.headers.get("referer")
        own = f"{request.url.scheme}://{request.headers.get('host', '')}"
        if not claimed or _origin_of(claimed) != own:
            return PlainTextResponse("Forbidden", status_code=403)
    return await call_next(request)


async def not_found_page(request: Request, exc: NotFound):
    return await _not_found_response(request, str(exc))


async def unknown_page(request: Request, exc: StarletteHTTPException):
    """A path that is no page at all gets the same screen (and report button); other statuses stay as they were."""
    if exc.status_code != 404:
        return await http_exception_handler(request, exc)
    return await _not_found_response(request, "找不到此頁面")


async def _not_found_response(request: Request, message: str):
    try:
        user = await run_in_threadpool(optional_user, request)
    except Exception:  # the page must still be shown
        user = None
    return templates.TemplateResponse(request, "error.html", {"user": user, "message": message}, status_code=404)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    prod = settings.env == "prod"
    if prod and (settings.secret_key == "dev" or len(settings.secret_key) < 32):
        raise RuntimeError("In prod, SECRET_KEY must be set to a random value of at least 32 characters")
    if prod and settings.photo_backend == "local":
        raise RuntimeError("In prod, PHOTO_BACKEND must be supabase (the local disk does not survive a deploy)")
    app = FastAPI(title="批號追蹤 PoC")
    app.state.photo_store = get_photo_store(settings)
    app.middleware("http")(check_origin)
    app.add_exception_handler(NotFound, not_found_page)
    app.add_exception_handler(StarletteHTTPException, unknown_page)
    app.add_middleware(ActivityMiddleware)  # outside check_origin (refusals are logged too), inside the session
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        same_site="lax",
        max_age=12 * 3600,
        https_only=prod,
    )
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    app.include_router(health_routes.router)
    app.include_router(auth_routes.router)
    app.include_router(items_routes.router)
    app.include_router(inbound_routes.router)
    app.include_router(baseline_routes.router)
    app.include_router(exchange_routes.router)
    app.include_router(loan_routes.router)
    app.include_router(return_routes.router)
    app.include_router(reconcile_routes.router)
    app.include_router(lot_routes.router)
    app.include_router(photo_routes.router)
    app.include_router(feedback_routes.router)
    app.include_router(export_routes.router)
    app.include_router(warehouse_routes.router)
    app.include_router(tray_routes.router)
    return app


app = create_app()
