from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="GATEWAY_", extra="ignore")
    database_url: str = "postgresql+asyncpg://gateway:gateway@postgres:5432/gateway"
    # Empty by default: the admin API stays disabled until a real secret is configured.
    admin_token: str = ""
    admin_cookie_secure: bool = False
    notification_token: str = ""
    bot_accounts_json: str = "[]"
    worker_poll_seconds: float = 1.0
    chat_reconcile_seconds: float = Field(default=300.0, gt=0)
    handler_configs_json: str = "{}"
    # CTS endpoints frequently use internal CAs that are absent from the container
    # trust store. Keep the historical behaviour but make the trade-off explicit.
    botx_verify_tls: bool = False
    kopatych_user_tokens: dict[str, SecretStr] = {}
    kopatych_connector_id: str = "express"
    kopatych_timezone: str = "Europe/Moscow"
    kopatych_delivery_mode: Literal["push", "poll"] = "poll"
    log_level: str = "INFO"


settings = Settings()
