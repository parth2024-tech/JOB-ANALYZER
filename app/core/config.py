"""Personal-first runtime configuration with optional Basic Auth for public cloud hosting."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def resolve_bind_host(explicit_host: str | None = None) -> str:
    """Bind 0.0.0.0 by default (and in PaaS/PORT environments), or 127.0.0.1 if explicitly passed."""
    if explicit_host:
        return explicit_host
    env_host = os.getenv("HOST", "").strip()
    if env_host:
        return env_host
    return "0.0.0.0"


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", extra="ignore", populate_by_name=True)

    port: int = Field(default=8080, alias="PORT")
    db_path: str = Field(default="jobs.db", alias="DB_PATH")
    config_path: str = Field(default="config.yaml", alias="CONFIG_PATH")
    proxy_url: str = Field(default="", alias="PROXY_URL")
    backup_sync_dir: str = Field(default="", alias="BACKUP_SYNC_DIR")
    heartbeat_ping_url: str = Field(default="", alias="HEARTBEAT_PING_URL")
    telegram_backup_chat_id: str = Field(default="", alias="TELEGRAM_BACKUP_CHAT_ID")

    # Optional HTTP Basic Auth (disabled locally by default; set both env vars to gate public deployments)
    basic_auth_user: str = Field(default="", alias="BASIC_AUTH_USER")
    basic_auth_pass: str = Field(default="", alias="BASIC_AUTH_PASS")

    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str = Field(default="", alias="TELEGRAM_CHAT_ID")


def get_settings() -> AppSettings:
    """Return environment-bound application settings."""
    return AppSettings()


def load_yaml_config(config_path: str | Path = "config.yaml") -> dict[str, Any]:
    path = Path(config_path)
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}
