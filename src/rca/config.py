"""App settings, read from environment variables and <project root>/.env (env vars win).

Field names match env vars case-insensitively: openrouter_api_key <- OPENROUTER_API_KEY.
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, ValidationError
from pydantic_settings import BaseSettings, SettingsConfigDict

# src/rca/config.py -> parents[0]=src/rca, [1]=src, [2]=project root
PROJECT_ROOT = Path(__file__).resolve().parents[2]
ENV_FILE = PROJECT_ROOT / ".env"
LOG_FILE = PROJECT_ROOT / "logs" / "app.log"
REPO_CACHE_DIR = PROJECT_ROOT / ".cache" / "repos"


class DatabaseSettings(BaseSettings):
    """Just the database settings, so Alembic migrations run without the app's other settings."""

    model_config = SettingsConfigDict(env_file=ENV_FILE, extra="ignore")

    # SecretStr because the URL holds the password. Default: deploy/docker-compose.yml's Postgres.
    database_url: SecretStr = SecretStr("postgresql+asyncpg://rca:rca@127.0.0.1:5432/rca")


class Settings(DatabaseSettings):
    env: Literal["dev", "test", "prod"] = "dev"
    openrouter_api_key: SecretStr  # required; SecretStr prints as '**********', never the value
    # openrouter/free picks a free model per request; e.g. anthropic/claude-opus-5.5 is paid.
    llm_model: str = "openrouter/free"
    log_file: Path = LOG_FILE
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # Job queue (arq). Default: deploy/docker-compose.yml's Redis. SecretStr: may hold a password.
    redis_url: SecretStr = SecretStr("redis://127.0.0.1:6379/0")
    # Where the worker clones registered repos, one folder per repo name.
    repo_cache_dir: Path = REPO_CACHE_DIR


class ConfigError(Exception):
    """A required setting is missing or a value is invalid."""


@lru_cache
def get_settings() -> Settings:
    """The settings from env / .env, read once and reused. Raises ConfigError with what to fix."""
    try:
        return Settings()
    except ValidationError as e:
        problems = "\n".join(
            f"  {'.'.join(map(str, err['loc'])).upper()}: {err['msg']}" for err in e.errors()
        )
        raise ConfigError(
            f"Invalid settings:\n{problems}\nSet them as environment variables or in {ENV_FILE}"
        ) from None
