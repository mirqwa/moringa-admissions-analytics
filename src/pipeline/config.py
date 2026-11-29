"""Load settings from environment variables and config/pipeline.yaml.

Secrets and anything that differs between machines (database host, passwords,
webhook URLs) come from environment variables, optionally via a local `.env`
file. Settings that describe the pipeline itself (source file names, schema
names) live in `config/pipeline.yaml` and are committed to Git.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

# In a source checkout the project root is two levels above this file. When the
# package is installed into site-packages (Docker image), that is no longer true,
# so the image sets MORINGA_PROJECT_ROOT explicitly.
PROJECT_ROOT = Path(os.environ.get("MORINGA_PROJECT_ROOT") or Path(__file__).resolve().parents[2])

REQUIRED_ENV = ("POSTGRES_HOST", "POSTGRES_PORT", "POSTGRES_DB", "POSTGRES_USER", "POSTGRES_PASSWORD")


class ConfigError(RuntimeError):
    """Raised when a required setting is missing or invalid."""


@dataclass(frozen=True)
class DatabaseSettings:
    host: str
    port: int
    name: str
    user: str
    password: str

    def url(self, database: str | None = None) -> str:
        """SQLAlchemy URL using the psycopg 3 driver."""
        return (
            f"postgresql+psycopg://{self.user}:{self.password}"
            f"@{self.host}:{self.port}/{database or self.name}"
        )

    def conninfo(self, database: str | None = None) -> str:
        """libpq connection string for plain psycopg connections."""
        return (
            f"host={self.host} port={self.port} dbname={database or self.name} "
            f"user={self.user} password={self.password}"
        )


@dataclass(frozen=True)
class Settings:
    db: DatabaseSettings
    data_dir: Path
    as_of_date: date | None
    log_level: str
    slack_webhook_url: str | None
    pipeline: dict[str, Any]
    # Secret for HMAC pseudonymisation. Optional here (the dashboard does not need it);
    # the transform step refuses to run without it.
    pii_hmac_key: str | None = None


def _resolve(path: str) -> Path:
    """Relative paths are relative to the project root, not the current directory."""
    p = Path(path)
    return p if p.is_absolute() else PROJECT_ROOT / p


def load_settings(env: dict[str, str] | None = None, load_env_file: bool = True) -> Settings:
    """Build Settings from the environment.

    `env` can be passed explicitly (used by tests); by default `os.environ` is
    read after loading `.env` from the project root if it exists. Real
    environment variables always win over the `.env` file.
    """
    if env is None:
        if load_env_file:
            load_dotenv(PROJECT_ROOT / ".env", override=False)
        env = dict(os.environ)

    missing = [name for name in REQUIRED_ENV if not env.get(name)]
    if missing:
        raise ConfigError(
            f"Missing required environment variable(s): {', '.join(missing)}. "
            "Copy .env.example to .env and fill them in."
        )

    try:
        port = int(env["POSTGRES_PORT"])
    except ValueError as exc:
        raise ConfigError(f"POSTGRES_PORT must be a number, got {env['POSTGRES_PORT']!r}") from exc

    as_of_raw = env.get("AS_OF_DATE") or None
    try:
        as_of_date = date.fromisoformat(as_of_raw) if as_of_raw else None
    except ValueError as exc:
        raise ConfigError(f"AS_OF_DATE must be YYYY-MM-DD, got {as_of_raw!r}") from exc

    config_path = _resolve(env.get("PIPELINE_CONFIG", "config/pipeline.yaml"))
    if not config_path.exists():
        raise ConfigError(f"Pipeline config file not found: {config_path}")
    with config_path.open(encoding="utf-8") as fh:
        pipeline = yaml.safe_load(fh) or {}

    return Settings(
        db=DatabaseSettings(
            host=env["POSTGRES_HOST"],
            port=port,
            name=env["POSTGRES_DB"],
            user=env["POSTGRES_USER"],
            password=env["POSTGRES_PASSWORD"],
        ),
        data_dir=_resolve(env.get("DATA_DIR", "data/raw")),
        as_of_date=as_of_date,
        log_level=env.get("LOG_LEVEL", "INFO"),
        slack_webhook_url=env.get("SLACK_WEBHOOK_URL") or None,
        pipeline=pipeline,
        pii_hmac_key=env.get("PII_HMAC_KEY") or None,
    )
