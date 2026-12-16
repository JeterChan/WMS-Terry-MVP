from typing import Literal

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    env: Literal["dev", "prod"] = "dev"
    database_url: str = "sqlite:///./dev.db"
    secret_key: str = "dev"
    photo_backend: Literal["local", "supabase"] = "local"
    photo_dir: str = "photos"
    supabase_url: str = ""
    supabase_service_key: str = ""
    supabase_bucket: str = "photos"

    @field_validator("database_url")
    @classmethod
    def _use_psycopg_3(cls, url: str) -> str:
        """Supabase shows `postgresql://` (older tools `postgres://`); only psycopg 3 is installed, so name it."""
        for scheme in ("postgresql://", "postgres://"):
            if url.startswith(scheme):
                return "postgresql+psycopg://" + url[len(scheme):]
        return url
