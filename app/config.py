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
    github_api_base: str = os.getenv("GITHUB_API_BASE", "https://api.github.com")
    e2b_api_key: str = os.getenv("E2B_API_KEY", "")
    e2b_template: str = os.getenv("E2B_TEMPLATE", "")
    e2b_timeout_seconds: float = float(os.getenv("E2B_TIMEOUT_SECONDS", "3600"))
    e2b_workspace_root: str = os.getenv("E2B_WORKSPACE_ROOT", "/home/user/workspace")
    storybook_generation_endpoint: str = os.getenv(
        "STORYBOOK_GENERATION_ENDPOINT",
        "http://127.0.0.1:8000/storybook/generate",
    )
    storybook_generation_timeout: float = 600.0
    storybook_generator_model: str = os.getenv(
        "STORYBOOK_GENERATOR_MODEL",
        "openai/gpt-4o-mini",
    )
    storybook_template_repo: str = os.getenv("STORYBOOK_TEMPLATE_REPO", "")

    mongodb_uri: str = os.getenv("MONGODB_URI", "")
    mongodb_db: str = "octo_studio"

    class Config:
        env_file = ".env"
        extra = "ignore"


@lru_cache
def get_settings() -> Settings:
    return Settings()
