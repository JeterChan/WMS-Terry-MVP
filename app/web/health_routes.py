from fastapi import APIRouter

router = APIRouter()


@router.get("/healthz")
def healthz():
    """For the host's health check: no login, no database, nothing about the configuration."""
    return {"status": "ok"}
