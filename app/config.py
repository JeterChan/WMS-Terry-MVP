from typing import Literal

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
