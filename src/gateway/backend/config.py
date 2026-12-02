from typing import Annotated, Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="GATEWAY_", extra="ignore", hide_input_in_errors=True)
    database_url: str = "postgresql+asyncpg://gateway:gateway@postgres:5432/gateway"
    # Empty disables the admin API.
    admin_token: Literal[""] | Annotated[str, Field(min_length=5)] = ""
    admin_cookie_secure: bool = False
    notification_token: str = ""
    bot_accounts_json: str = "[]"
    worker_poll_seconds: float = 1.0
    chat_reconcile_seconds: float = Field(default=300.0, gt=0)
    handler_configs_json: str = "{}"
    # CTS BotX endpoints and external systems (REST connectors, A2A executors)
    # frequently use internal CAs that are absent from the container trust store.
    # Keep the historical behaviour but make the trade-off explicit; LLM
    # connections have their own GATEWAY_AGENT_LLM_VERIFY_TLS switch.
    botx_verify_tls: bool = False
    kopatych_user_tokens: dict[str, SecretStr] = {}
    kopatych_connector_id: str = "express"
    kopatych_timezone: str = "Europe/Moscow"
    kopatych_delivery_mode: Literal["push", "poll"] = "poll"
    # Agent (LLM + A2A). The connector id is shared with the legacy assignment integration.
    agent_llm_base_url: str = ""
    agent_llm_connector: Literal["openai_http", "litellm_http"] = "litellm_http"
    agent_llm_api_key: SecretStr = SecretStr("")
    agent_llm_model: str = ""
    agent_llm_timeout: float = Field(default=60.0, gt=0)
    agent_llm_check_max_retries: int = Field(default=3, ge=0, le=10)
    agent_llm_max_attempts: int = Field(default=3, ge=1, le=10)
    agent_llm_max_tokens: int = Field(default=2048, ge=1)
    agent_llm_temperature: float = Field(default=0.2, ge=0)
    agent_llm_verify_tls: bool = True
    agent_llm_ca_bundle: str = ""
    agent_history_max_messages: int = Field(default=100, ge=1)
    agent_history_max_chars: int = Field(default=24000, ge=1000)
    # Must exceed the worst case of one pass (LLM attempts × timeout + backoff).
    agent_lock_stale_seconds: float = Field(default=300.0, gt=0)
    agent_message_max_attempts: int = Field(default=3, ge=1)
    agent_task_max_attempts: int = Field(default=8, ge=1)
    agent_task_poll_seconds: float = Field(default=5.0, gt=0)
    log_level: str = "INFO"


settings = Settings()
