from pydantic_settings import BaseSettings
from functools import lru_cache
import os

class Settings(BaseSettings):
    app_name: str = "Octo Studio"
    app_version: str = "1.0.0"
    app_description: str = "Vibe Coding Platform — Prompt to Wireframe Generator"
    debug: bool = False

    openrouter_api_key: str = os.getenv("OPENROUTER_API_KEY", "")
    openrouter_base_url: str = "https://openrouter.ai/api/v1/chat/completions"
    default_model: str = "gpt-5-mini"
    request_timeout: float = 120.0

    mongodb_uri: str = os.getenv("MONGODB_URI", "")
    mongodb_db: str = "octo_studio"

    class Config:
        env_file = ".env"


@lru_cache
def get_settings() -> Settings:
    return Settings()
