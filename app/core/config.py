"""Centralized application configuration with strict secret handling."""
from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any

import yaml
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class SecuritySettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", extra="ignore", populate_by_name=True)

    api_auth_token: str = Field(default="", alias="API_AUTH_TOKEN")
    allowed_origins_raw: str = Field(default="", alias="ALLOWED_ORIGINS")
    host: str = Field(default="127.0.0.1", alias="HOST")
    port: int = Field(default=8080, alias="PORT")
    rate_limit_rpm: int = Field(default=120, alias="RATE_LIMIT_RPM")
    mutate_rate_limit_rpm: int = Field(default=30, alias="MUTATE_RATE_LIMIT_RPM")
    telegram_bot_token: str = Field(default="", alias="TELEGRAM_BOT_TOKEN")
    telegram_chat_id: str = Field(default="", alias="TELEGRAM_CHAT_ID")
    telegram_admin_chat_id: str = Field(default="", alias="TELEGRAM_ADMIN_CHAT_ID")

    def allowed_origins(self) -> set[str]:
        if self.allowed_origins_raw.strip():
            return {o.strip().rstrip("/") for o in self.allowed_origins_raw.split(",") if o.strip()}
        return {
            f"http://127.0.0.1:{self.port}",
            f"http://localhost:{self.port}",
        }


def resolve_auth_token(explicit_token: str | None = None, env_token: str | None = None) -> str:
    """Resolve API auth token from explicit arg, env var, or generate ephemeral token."""
    if explicit_token:
        return explicit_token
    if env_token:
        return env_token
    from_env = os.getenv("API_AUTH_TOKEN", "").strip()
    if from_env:
        return from_env
    return secrets.token_urlsafe(32)


def load_yaml_config(config_path: str | Path = "config.yaml") -> dict[str, Any]:
    path = Path(config_path)
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}
