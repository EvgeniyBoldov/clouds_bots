import uuid
from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    text,
    true,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from .secrets import EncryptedText


class Base(DeclarativeBase): pass


class Bot(Base):
    __tablename__ = "bots"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, server_default=text("(gen_random_uuid())"), default=lambda: "botx-" + uuid.uuid4().hex)
    name: Mapped[str] = mapped_column(String(200))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    default_handler: Mapped[str] = mapped_column(String(100), default="echo")
    template_id: Mapped[str] = mapped_column(String(64), default="echo", server_default="echo")
    cts_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    secret_key: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    credential_revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class InternalBot(Base):
    __tablename__ = "internal_bots"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    slug: Mapped[str] = mapped_column(String(64), unique=True, server_default=text("(gen_random_uuid())"), default=lambda: "bot-" + uuid.uuid4().hex)
    name: Mapped[str] = mapped_column(String(200))
    template_id: Mapped[str] = mapped_column(String(64), default="echo")
    default_handler: Mapped[str] = mapped_column(String(100), default="echo")
    botx_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("bots.id", ondelete="SET NULL"), unique=True)
    a2a_confirmation_enabled: Mapped[bool | None] = mapped_column(Boolean)
    a2a_input_enabled: Mapped[bool | None] = mapped_column(Boolean)
    accesses: Mapped[list["BotSystemAccess"]] = relationship(lazy="selectin", passive_deletes=True, cascade="all, delete-orphan")
    groups_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    group_history_enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")


class BotTestChat(Base):
    __tablename__ = "bot_test_chats"
    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    internal_bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("internal_bots.id", ondelete="CASCADE"))


class Chat(Base):
    __tablename__ = "chats"
    id: Mapped[int] = mapped_column(primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), ForeignKey("bots.id", ondelete="CASCADE"))
    chat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    chat_type: Mapped[str] = mapped_column(String(32), default="group")
    history_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    handler_name: Mapped[str | None] = mapped_column(String(100))
    settings: Mapped[dict] = mapped_column(JSONB, default=dict)
    user_huid: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    available: Mapped[bool] = mapped_column(Boolean, server_default="true")
    seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("bot_id", "chat_id"),
        Index(
            "uq_chats_active_personal", "bot_id", "user_huid", unique=True,
            postgresql_where=text("available AND chat_type = 'personal'"),
            sqlite_where=text("available AND chat_type = 'personal'"),
        ),
    )


class Message(Base):
    __tablename__ = "messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    chat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), index=True)
    message_id: Mapped[str] = mapped_column(String(200))
    sender_id: Mapped[str] = mapped_column(String(200))
    sender_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    direction: Mapped[str] = mapped_column(String(16))
    body: Mapped[str] = mapped_column(Text)
    message_type: Mapped[str] = mapped_column(String(64), default="text")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    metadata_json: Mapped[dict] = mapped_column("metadata", JSONB, default=dict)
    __table_args__ = (UniqueConstraint("bot_id", "message_id", "direction"), Index("ix_messages_history", "bot_id", "chat_id", "created_at"))


class ChatHistoryReset(Base):
    __tablename__ = "chat_history_resets"
    bot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    chat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    job_id: Mapped[int] = mapped_column(Integer)


class InboundEvent(Base):
    __tablename__ = "inbound_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    message_id: Mapped[str] = mapped_column(String(200))
    chat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    payload: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        UniqueConstraint("bot_id", "message_id"),
        Index("ix_inbound_events_created_at", "created_at"),
    )


class UserGrant(Base):
    __tablename__ = "user_grants"
    id: Mapped[int] = mapped_column(primary_key=True)
    internal_bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("internal_bots.id", ondelete="CASCADE"))
    user_id: Mapped[str] = mapped_column(String(200))
    identity_type: Mapped[str] = mapped_column(String(16), default="huid", server_default="huid")
    identity_value: Mapped[str | None] = mapped_column(String(320), nullable=True)
    ad_domain: Mapped[str | None] = mapped_column(String(255), nullable=True)
    display_name: Mapped[str | None] = mapped_column(String(200))
    email: Mapped[str | None] = mapped_column(String(320))
    permission: Mapped[str] = mapped_column(String(100), default="use")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (UniqueConstraint("internal_bot_id", "user_id", "permission"),)


class NotificationIntegration(Base):
    __tablename__ = "notification_integrations"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    slug: Mapped[str | None] = mapped_column(String(64), unique=True, index=True)
    protocol: Mapped[str | None] = mapped_column(String(4))
    outbound_url: Mapped[str | None] = mapped_column(String(2048))
    verify_tls: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class BotSystemAccess(Base):
    __tablename__ = "bot_system_accesses"
    id: Mapped[int] = mapped_column(primary_key=True)
    internal_bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("internal_bots.id", ondelete="CASCADE"))
    system_id: Mapped[int] = mapped_column(ForeignKey("notification_integrations.id", ondelete="CASCADE"))
    auth_type: Mapped[str] = mapped_column(String(16))
    auth_header_name: Mapped[str | None] = mapped_column(String(128))
    token: Mapped[str | None] = mapped_column(EncryptedText)
    source: Mapped[str | None] = mapped_column(String(97))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    __table_args__ = (UniqueConstraint("internal_bot_id", "system_id"),)


class ExternalA2AAgent(Base):
    __tablename__ = "external_a2a_agents"
    id: Mapped[int] = mapped_column(primary_key=True)
    integration_id: Mapped[int] = mapped_column(
        ForeignKey("notification_integrations.id", ondelete="CASCADE"), index=True,
    )
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text)
    # Identifies the chosen agent to the external system (task body field "agent").
    slug: Mapped[str | None] = mapped_column(String(64), nullable=True)
    __table_args__ = (
        Index("uq_external_a2a_agent_slug", "integration_id", "slug", unique=True),
    )


class NotificationToken(Base):
    __tablename__ = "notification_tokens"
    id: Mapped[int] = mapped_column(primary_key=True)
    integration_id: Mapped[int] = mapped_column(ForeignKey("notification_integrations.id", ondelete="CASCADE"), index=True)
    bot_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    purpose: Mapped[str] = mapped_column(String(24), server_default="notification")
    digest: Mapped[str] = mapped_column(String(64), unique=True)
    prefix: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        ForeignKeyConstraint(
            ["integration_id", "bot_id"],
            ["notification_routes.integration_id", "notification_routes.bot_id"],
            name="notification_tokens_route_fkey",
            ondelete="CASCADE",
        ),
    )


class NotificationRoute(Base):
    __tablename__ = "notification_routes"
    integration_id: Mapped[int] = mapped_column(ForeignKey("notification_integrations.id", ondelete="CASCADE"), primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"), primary_key=True)
    chat_ids: Mapped[list[str]] = mapped_column(JSONB, default=list)


class Job(Base):
    __tablename__ = "jobs"
    id: Mapped[int] = mapped_column(primary_key=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    chat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    payload: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    # Delayed retry: set when BotX was unavailable, cleared once the time comes.
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    notification_token_id: Mapped[int | None] = mapped_column(ForeignKey("notification_tokens.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (
        Index("ix_jobs_notification_token_id_id", "notification_token_id", "id"),
        Index("ix_jobs_created_at", "created_at"),
    )


class KopatychRun(Base):
    __tablename__ = "kopatych_runs"

    request_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    internal_bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("internal_bots.id", ondelete="CASCADE"))
    bot_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"))
    external_system_id: Mapped[int] = mapped_column(ForeignKey("notification_integrations.id", ondelete="CASCADE"))
    portal_url: Mapped[str] = mapped_column(String(2048))
    chat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    sender_id: Mapped[str] = mapped_column(String(200))
    source_message_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    cursor: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    pending_ack_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    last_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    question_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    pause_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    response_type: Mapped[str | None] = mapped_column(String(16))
    terminal: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    status: Mapped[str] = mapped_column(String(32), server_default="pending")
    delivery_mode: Mapped[str] = mapped_column(String(8), server_default="poll")
    callback_sequence: Mapped[int] = mapped_column(Integer, server_default="0")
    identity_mail: Mapped[str | None] = mapped_column(String(320))
    poll_after: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @property
    def transport_bot_id(self) -> uuid.UUID:
        return self.bot_id or self.internal_bot_id

    __table_args__ = (
        UniqueConstraint("bot_id", "source_message_id"),
        UniqueConstraint("external_system_id", "run_id", name="uq_kopatych_system_run"),
        Index("ix_kopatych_runs_poll", "terminal", "poll_after"),
        Index("ix_kopatych_runs_question", "bot_id", "chat_id", "question_message_id"),
    )


class AssignmentEvent(Base):
    __tablename__ = "assignment_events"
    request_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("kopatych_runs.request_id", ondelete="CASCADE"), primary_key=True,
    )
    event_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    sequence: Mapped[int] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JSONB)
    delivered_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    __table_args__ = (UniqueConstraint("request_id", "sequence"),)


class AgentLLM(Base):
    """A model connection (portal ``model_registry`` connector): OpenAI-compatible or LiteLLM."""
    __tablename__ = "agent_llms"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    connector: Mapped[str] = mapped_column(String(32), default="openai_http", server_default="openai_http")
    base_url: Mapped[str] = mapped_column(String(500))
    model: Mapped[str] = mapped_column(String(255))
    api_key: Mapped[str | None] = mapped_column(EncryptedText, nullable=True)
    auth_header_name: Mapped[str | None] = mapped_column(String(128))
    auth_scheme: Mapped[str | None] = mapped_column(String(6))
    verify_tls: Mapped[bool] = mapped_column(Boolean, default=True, server_default=true())
    ca_bundle: Mapped[str | None] = mapped_column(Text)
    timeout_seconds: Mapped[int] = mapped_column(Integer, default=60, server_default="60")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )


class Agent(Base):
    """An LLM-driven agent bound to at most one internal bot; the prompt is versioned.

    The agent can be created before the bot exists (``internal_bot_id`` is NULL until an
    administrator attaches it as the bot's brain).
    """
    __tablename__ = "agents"
    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    internal_bot_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("internal_bots.id", ondelete="CASCADE"), unique=True, nullable=True,
    )
    llm_id: Mapped[int | None] = mapped_column(
        ForeignKey("agent_llms.id", ondelete="SET NULL"), nullable=True,
    )
    planner_system_id: Mapped[int | None] = mapped_column(
        ForeignKey("notification_integrations.id", ondelete="SET NULL"),
    )
    a2a_targets_configured: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    prompt: Mapped[str] = mapped_column(Text)
    prompt_revision: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    updated_by: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(),
    )


class AgentA2ATarget(Base):
    __tablename__ = "agent_a2a_targets"
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    target_id: Mapped[int] = mapped_column(
        ForeignKey("external_a2a_agents.id", ondelete="CASCADE"), primary_key=True, index=True,
    )


class AgentPromptRevision(Base):
    """Immutable prompt text per revision so a pass can always read the version it pinned."""
    __tablename__ = "agent_prompt_revisions"
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), primary_key=True)
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    prompt: Mapped[str] = mapped_column(Text)
    author: Mapped[str | None] = mapped_column(String(100), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentConversation(Base):
    """One dialog of a bot (chat) driven by an agent.

    ``conversation_id`` is the external dialog identifier from the A2A contract and the
    primary key of the other agent tables.
    """
    __tablename__ = "agent_conversations"
    conversation_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    agent_id: Mapped[int] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), index=True)
    internal_bot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    bot_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"))
    chat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    chat_type: Mapped[str] = mapped_column(String(16))
    next_wake_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    schedule_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    context_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    initiator_huid: Mapped[str | None] = mapped_column(String(200), nullable=True)
    initiator_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # The last initiator's device zone; the model gets wall-clock facts in it.
    timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reply_to_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (Index("ix_agent_conversations_wake", "next_wake_at"),)


class AgentEvent(Base):
    """Durable wake-up queue: bot messages, timers and A2A results with a unique source key."""
    __tablename__ = "agent_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("agent_conversations.conversation_id", ondelete="CASCADE"))
    context_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    source_key: Mapped[str] = mapped_column(String(320), unique=True)
    kind: Mapped[str] = mapped_column(String(16))
    payload: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    not_before: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lock_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (
        Index("ix_agent_events_due", "status", "not_before", "id"),
        Index("ix_agent_events_created_at", "created_at"),
    )


class AgentPass(Base):
    """One LLM pass over one event; its state is separate from task and delivery state."""
    __tablename__ = "agent_passes"
    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("agent_events.id", ondelete="CASCADE"), unique=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("agent_conversations.conversation_id", ondelete="CASCADE"))
    prompt_revision: Mapped[int] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), server_default="processing")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    model: Mapped[str | None] = mapped_column(String(255), nullable=True)
    decision: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentMessage(Base):
    """Dialog transcript seen by the agent: incoming user messages and outgoing agent replies."""
    __tablename__ = "agent_messages"
    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("agent_conversations.conversation_id", ondelete="CASCADE"))
    message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    sender_id: Mapped[str | None] = mapped_column(String(200), nullable=True)
    sender_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    direction: Mapped[str] = mapped_column(String(16))
    body: Mapped[str] = mapped_column(Text)
    event_id: Mapped[int | None] = mapped_column(ForeignKey("agent_events.id", ondelete="SET NULL"), nullable=True)
    pass_id: Mapped[int | None] = mapped_column(ForeignKey("agent_passes.id", ondelete="SET NULL"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (Index("ix_agent_messages_dialog", "conversation_id", "id"),)


class WorkRequest(Base):
    __tablename__ = "work_requests"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    integration_id: Mapped[int] = mapped_column(ForeignKey("notification_integrations.id", ondelete="CASCADE"))
    internal_bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("internal_bots.id", ondelete="CASCADE"))
    bot_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("bots.id", ondelete="CASCADE"))
    launch_key: Mapped[str] = mapped_column(String(255))
    external_id: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(20), default="pending")
    chat_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    parameters: Mapped[dict] = mapped_column(JSONB)
    members: Mapped[list[dict]] = mapped_column(JSONB, default=list)
    credentials: Mapped[str | None] = mapped_column(Text, deferred=True, deferred_raiseload=True)
    error: Mapped[str | None] = mapped_column(String(100))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    __table_args__ = (
        UniqueConstraint("integration_id", "launch_key", name="uq_work_requests_launch"),
        UniqueConstraint("bot_id", "chat_id", name="uq_work_requests_chat"),
    )


class AgentTask(Base):
    """A delegation to Pochemuchka; ``task_id`` is assigned once and used as the idempotency key."""
    __tablename__ = "agent_tasks"
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[str] = mapped_column(String(255), unique=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("agent_conversations.conversation_id", ondelete="CASCADE"))
    context_version: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    internal_bot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    bot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    chat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    reply_to_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    initiator_huid: Mapped[str] = mapped_column(String(200))
    initiator_name: Mapped[str | None] = mapped_column(String(200), nullable=True)
    initiator_mail: Mapped[str | None] = mapped_column(String(320), nullable=True)
    initiator_timezone: Mapped[str | None] = mapped_column(String(64), nullable=True)
    initiator_identity: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    pass_id: Mapped[int | None] = mapped_column(ForeignKey("agent_passes.id", ondelete="SET NULL"), nullable=True)
    external_system_id: Mapped[int | None] = mapped_column(ForeignKey("notification_integrations.id", ondelete="SET NULL"), nullable=True)
    a2a_target: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    allow_confirmation: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    allow_input: Mapped[bool] = mapped_column(Boolean, default=False, server_default=false())
    confirmation_endpoint: Mapped[str | None] = mapped_column(Text)
    confirmation_bearer: Mapped[str | None] = mapped_column(EncryptedText, deferred=True, deferred_raiseload=True)
    # Keep the scope identifier if its request is removed so submission fails closed.
    work_request_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    text: Mapped[str] = mapped_column(Text)
    referenced_context: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="pending", server_default="pending")
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    __table_args__ = (Index("ix_agent_tasks_dialog", "conversation_id", "status"),)


class AgentConfirmation(Base):
    """A Portal pause and its BotX response, including the delivery state."""
    __tablename__ = "agent_confirmations"
    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.task_id", ondelete="CASCADE"), primary_key=True)
    pause_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True)
    external_system_id: Mapped[int] = mapped_column(Integer)
    bot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    chat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    initiator_huid: Mapped[str] = mapped_column(String(200))
    question_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    response_type: Mapped[str] = mapped_column(String(8), default="boolean", server_default="boolean")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    decision_event_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True))
    decision_value: Mapped[bool | None] = mapped_column(Boolean)
    decision_text: Mapped[str | None] = mapped_column(EncryptedText, deferred=True, deferred_raiseload=True)
    decision_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        Index("ix_agent_confirmations_question", "bot_id", "chat_id", "question_message_id", unique=True),
    )


class AgentResult(Base):
    """The single terminal A2A outcome accepted for a task, stored with the exact body."""
    __tablename__ = "agent_results"
    id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[str] = mapped_column(ForeignKey("agent_tasks.task_id", ondelete="CASCADE"), unique=True)
    event_id: Mapped[str] = mapped_column(String(255))
    conversation_id: Mapped[str] = mapped_column(String(255))
    status: Mapped[str] = mapped_column(String(24))
    payload: Mapped[dict] = mapped_column(JSONB)
    raw: Mapped[dict] = mapped_column(JSONB)
    integration_id: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AgentAction(Base):
    """Outgoing work (BotX send or task submission) delivered independently under a durable key."""
    __tablename__ = "agent_actions"
    id: Mapped[int] = mapped_column(primary_key=True)
    pass_id: Mapped[int] = mapped_column(ForeignKey("agent_passes.id", ondelete="CASCADE"))
    conversation_id: Mapped[str] = mapped_column(ForeignKey("agent_conversations.conversation_id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(16))
    dedup_key: Mapped[str] = mapped_column(String(320), unique=True)
    task_id: Mapped[str | None] = mapped_column(ForeignKey("agent_tasks.task_id", ondelete="SET NULL"), nullable=True)
    message_ref: Mapped[int | None] = mapped_column(ForeignKey("agent_messages.id", ondelete="SET NULL"), nullable=True)
    bot_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    chat_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True))
    payload: Mapped[dict] = mapped_column(JSONB)
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    locked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lock_token: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    delivered_message_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    __table_args__ = (Index("ix_agent_actions_due", "status", "next_attempt_at", "id"),)
