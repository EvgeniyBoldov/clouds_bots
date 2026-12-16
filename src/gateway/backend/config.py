import binascii
from typing import Annotated, Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="GATEWAY_", extra="ignore", hide_input_in_errors=True)
    database_url: str = "postgresql+asyncpg://gateway:gateway@postgres:5432/gateway"
    # Empty disables the admin API.
    admin_token: Literal[""] | Annotated[str, Field(min_length=5)] = ""
    # Optional read-only credential: it may only call safe (GET/HEAD/OPTIONS) admin routes.
    admin_readonly_token: Literal[""] | Annotated[str, Field(min_length=5)] = ""
    admin_cookie_secure: bool = False
    # Trust X-Real-IP (set by the reverse proxy) for login throttling keys.
    # Keep false when the app is reachable directly: a spoofable header would
    # let an attacker bypass the per-address lockout.
    admin_trust_proxy_headers: bool = False
    # Failed login throttling. Counters are kept in process memory, so every
    # uvicorn worker enforces its own limit; use a shared store for a cluster.
    admin_login_max_attempts: int = Field(default=5, ge=1, le=100)
    admin_login_lock_seconds: float = Field(default=300.0, gt=0)
    # Fernet key used to encrypt credentials at rest. Empty keeps legacy
    # plaintext behaviour; set it in production and run
    # ``python -m gateway.encrypt_credentials`` once.
    secret_encryption_key: str = ""
    notification_token: str = ""
    # Optional read-only token for GET /metrics. Admin and read-only tokens also work.
    metrics_token: str = ""
    bot_accounts_json: str = "[]"
    worker_poll_seconds: float = 1.0
    # How often each process reloads the BotX credential snapshot. Admin
    # changes are published to the process that served them immediately; this
    # poll propagates them to the other replicas/workers.
    credential_sync_seconds: float = Field(default=30.0, ge=5)
    chat_reconcile_seconds: float = Field(default=300.0, gt=0)
    # Deduplication cache for inbound BotX messages. Rows older than this are
    # safe to drop: BotX does not redeliver messages after a week.
    inbound_event_retention_seconds: int = Field(default=7 * 24 * 3600, ge=60)
    retention_sweep_seconds: float = Field(default=3600.0, gt=0)
    # Database pool tuning. Ignored for sqlite URLs used by tests.
    db_pool_size: int = Field(default=5, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout: float = Field(default=30.0, gt=0)
    db_pool_recycle: int = Field(default=1800, ge=0)
    # Interactive documentation exposes the whole admin API shape. Keep it off
    # on public deployments and enable it only for local development.
    docs_enabled: bool = False
    handler_configs_json: str = "{}"  # Legacy configuration for built-in /summary.
    # CTS BotX endpoints are expected to present a certificate chain trusted by
    # the container. Set this to false explicitly for internal CAs that are not
    # installed in the image. Affects BotX only: REST/A2A connections are
    # controlled by ``external_verify_tls`` and LLMs by ``agent_llm_verify_tls``.
    botx_verify_tls: bool = True
    # Global escape hatch for REST/A2A connections. Saved per-system TLS
    # settings win unless this is explicitly false. Keep it separate from
    # ``botx_verify_tls`` so disabling CTS verification cannot silently weaken
    # other integrations.
    external_verify_tls: bool = True
    # Read only by historical Alembic revision 0019 when backfilling saved connections.
    kopatych_connector_id: str = "express"
    kopatych_timezone: str = "Europe/Moscow"
    kopatych_delivery_mode: Literal["push", "poll"] = "poll"
    agent_llm_verify_tls: bool | None = None
    agent_llm_check_max_retries: int = Field(default=3, ge=0, le=10)
    agent_llm_max_attempts: int = Field(default=3, ge=1, le=10)
    agent_llm_max_tokens: int = Field(default=2048, ge=1)
    agent_llm_temperature: float = Field(default=0.2, ge=0)
    agent_history_max_messages: int = Field(default=100, ge=1)
    agent_history_max_chars: int = Field(default=24000, ge=1000)
    # Live passes renew their lease; abandoned claims become recoverable after this interval.
    agent_lock_stale_seconds: float = Field(default=300.0, gt=0)
    agent_message_max_attempts: int = Field(default=3, ge=1)
    agent_event_max_attempts: int = Field(default=5, ge=1)
    agent_task_max_attempts: int = Field(default=8, ge=1)
    agent_task_poll_seconds: float = Field(default=5.0, gt=0)
    botx_user_lookup_trace: bool = False
    log_level: str = "INFO"

    @field_validator("secret_encryption_key")
    @classmethod
    def _validate_encryption_key(cls, value: str) -> str:
        if not value:
            return value
        from cryptography.fernet import Fernet

        try:
            Fernet(value.encode("ascii"))
        except UnicodeEncodeError as exc:
            raise ValueError(
                "GATEWAY_SECRET_ENCRYPTION_KEY must contain only ASCII characters"
            ) from exc
        except (ValueError, binascii.Error) as exc:
            raise ValueError(
                "GATEWAY_SECRET_ENCRYPTION_KEY must be a valid Fernet key "
                "(32 url-safe base64 encoded bytes)"
            ) from exc
        return value

    @model_validator(mode="after")
    def _validate_admin_tokens(self) -> "Settings":
        if self.admin_readonly_token and self.admin_readonly_token == self.admin_token:
            raise ValueError("GATEWAY_ADMIN_READONLY_TOKEN must differ from GATEWAY_ADMIN_TOKEN")
        return self

    @property
    def skip_external_tls_verification(self) -> bool:
        # An explicit false applies to every REST/A2A connection, even one that
        # saved verify_tls=true. The default is secure and does not override
        # the TLS setting saved on an external system.
        return not self.external_verify_tls


settings = Settings()
