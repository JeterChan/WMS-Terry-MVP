from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.config import Settings
from app.web import auth_routes

BASE_DIR = Path(__file__).parent


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings()
    prod = settings.env == "prod"
    if prod and (settings.secret_key == "dev" or len(settings.secret_key) < 32):
        raise RuntimeError("In prod, SECRET_KEY must be set to a random value of at least 32 characters")
    app = FastAPI(title="批號追蹤 PoC")
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.secret_key,
        same_site="lax",
        max_age=12 * 3600,
        https_only=prod,
    )
    app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
    app.include_router(auth_routes.router)
    return app


app = create_app()
