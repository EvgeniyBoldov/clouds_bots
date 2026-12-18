"""Notification, chat and user-facing message endpoints."""
import uuid

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import ValidationError
from sqlalchemy import select

from .. import db
from ..backend import botx_client, credential_trace
from ..backend.models import (
    Bot,
    Chat,
    InternalBot,
    Job,
    Message,
    NotificationToken,
    WorkRequest,
)
from ..schemas import (
    BotXNotifyRequest,
    ChatMessageRequest,
    CreateChatRequest,
    SendMessageRequest,
    StartWorkRequest,
    UserLookupRequest,
)
from ..security import authorized, authorized_notification
from ..services import work_requests
from ..services.messages import (
    allows_notification,
    has_system_link,
    require_botx,
    resolve_internal_target,
    authorize_run,
    enqueue_message,
)

router = APIRouter()


@router.post("/api/v1/messages", status_code=202)
@router.post("/api/v1/notifications", status_code=202)
async def send_message(
    req: SendMessageRequest,
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    return await enqueue_message(req, token)


@router.post(
    "/api/v1/admin/botx/{bot_id}/notify",
    dependencies=[Depends(authorized)],
    status_code=202,
)
async def send_botx_message(bot_id: uuid.UUID, req: BotXNotifyRequest):
    """Отправить личное сообщение пользователю через это подключение BotX.

    Идёт общим путём уведомлений: пользователь ищется по почте в каталоге
    eXpress, сообщение ставится в очередь в его личный чат с этим ботом.
    Токен внешней системы не нужен — права проверяет админ-авторизация.
    """
    return await enqueue_message(
        SendMessageRequest(text=req.text, bot_id=bot_id, email=req.email),
        None,
    )


@router.get("/api/v1/messages/{job_id}")
@router.get("/api/v1/notifications/{job_id}")
async def notification_status(
    job_id: int = Path(ge=1, le=2_147_483_647),
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    async with db.Session() as session:
        job = await session.get(Job, job_id)
        if not job or job.payload.get("kind") not in {"notification", "create_chat"}:
            raise HTTPException(404, "Notification not found")
        if token:
            owner = (
                await session.get(NotificationToken, job.notification_token_id)
                if job.notification_token_id
                else None
            )
            internal_bot_id = job.payload.get("internal_bot_id")
            if not owner or owner.integration_id != token.integration_id:
                raise HTTPException(404, "Notification not found")
            allowed = (
                await has_system_link(session, token, uuid.UUID(internal_bot_id))
                if internal_bot_id else
                await allows_notification(
                    session, token, job.bot_id, job.chat_id,
                    user_targeted=job.payload.get("user_huid") is not None,
                )
            )
            if not allowed:
                raise HTTPException(404, "Notification not found")
        result = {"job_id": job.id, "status": job.status, "attempts": job.attempts}
        if job.payload.get("kind") == "create_chat":
            # Создание чата: результат появляется после отработки задания.
            result.update({
                "chat_id": job.payload.get("chat_id"),
                "members": job.payload.get("members"),
                "delivery_error": job.payload.get("delivery_error"),
            })
        return result


@router.get(
    "/api/v1/chats/{chat_id}/messages",
    summary="Read messages received from BotX in the assignment's source chat",
)
async def read_chat_messages(
    chat_id: uuid.UUID,
    run_id: uuid.UUID = Query(),  # noqa: B008
    limit: int = Query(default=50, ge=1, le=500),
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    if token is None:
        raise HTTPException(401, "Integration token required")
    async with db.Session() as session:
        run = await authorize_run(session, token, run_id)
        if chat_id != run.chat_id:
            raise HTTPException(
                403, "History is only available for the source chat of the run"
            )
        if not await allows_notification(session, token, run.bot_id, chat_id):
            raise HTTPException(403, "System is not authorized for this BotX chat")
        chat = await session.scalar(
            select(Chat).where(Chat.bot_id == run.bot_id, Chat.chat_id == chat_id)
        )
        bot = await session.get(Bot, run.bot_id)
        if not chat or not chat.available or not bot or not bot.enabled:
            raise HTTPException(404, "Chat not available for this bot")
        internal_bot = await session.get(InternalBot, run.internal_bot_id)
        if (
            not internal_bot
            or internal_bot.botx_id != bot.id
            or not (
                chat.history_enabled
                if chat.chat_type == "personal"
                else internal_bot.groups_enabled
            )
        ):
            raise HTTPException(403, "Chat history is disabled")
        rows = (
            await session.scalars(
                select(Message).where(
                    Message.bot_id == run.bot_id,
                    Message.chat_id == chat_id,
                ).order_by(Message.created_at.desc(), Message.id.desc()).limit(limit)
            )
        ).all()
        return {"chat_id": str(chat_id), "messages": [
            {
                "message_id": row.message_id,
                "sender_id": row.sender_id,
                "sender_name": row.sender_name,
                "direction": row.direction,
                "text": row.body,
                "created_at": row.created_at,
                "message_type": row.message_type,
            }
            for row in reversed(rows)
        ]}


@router.post("/api/v1/chats/{chat_id}/messages", status_code=202)
async def send_chat_message(
    chat_id: uuid.UUID,
    req: ChatMessageRequest,
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    if req.chat_id is not None and req.chat_id != chat_id:
        raise HTTPException(422, "Body chat_id must match the path")
    return await enqueue_message(
        SendMessageRequest(text=req.text, bot_id=req.bot_id, chat_id=chat_id),
        token,
    )


@router.post(
    "/api/v1/chats",
    status_code=202,
    summary="Queue a group chat creation on the bot's BotX",
)
async def create_group_chat(
    req: CreateChatRequest,
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    """Поставить в очередь создание группового чата от имени внутреннего бота."""
    if token is None:
        raise HTTPException(401, "Integration token required")
    async with db.Session.begin() as session:
        if req.bot_slug is not None:
            if req.bot_id is not None:
                raise HTTPException(422, "Specify only bot_slug")
            internal = await resolve_internal_target(session, token, req.bot_slug)
            if not internal.groups_enabled:
                raise HTTPException(409, "Group chats are disabled for this internal bot")
            bot_id = (await require_botx(session, internal.botx_id)).id
        else:
            if token.bot_id is None:
                raise HTTPException(
                    422, "A route-scoped token is required: it selects the BotX of the internal bot"
                )
            if req.bot_id is not None and req.bot_id != token.bot_id:
                raise HTTPException(403, "bot_id does not match the token's BotX route")
            bot_id = token.bot_id
            if not await allows_notification(session, token, bot_id, None, user_targeted=True):
                raise HTTPException(403, "System is not authorized to act on this BotX")
            record = await session.get(Bot, bot_id)
            if not record or not record.enabled or not record.cts_url or not record.secret_key:
                raise HTTPException(404, "Bot not found or not connected")
            internal = await session.scalar(
                select(InternalBot).where(InternalBot.botx_id == bot_id)
            )
            if internal is None:
                raise HTTPException(
                    409, "This BotX connection has no internal bot; chat creation requires one"
                )
        job = Job(
            bot_id=bot_id,
            chat_id=uuid.uuid4(),
            payload={
                "kind": "create_chat",
                "bot_id": str(bot_id),
                **({"internal_bot_id": str(internal.id)} if req.bot_slug else {}),
                "request": req.model_dump(mode="json", exclude={"bot_slug"} if req.bot_slug is None else None),
            },
            notification_token_id=token.id,
        )
        session.add(job)
        await session.flush()
    credential_trace.trace(
        "gateway_chat_request_committed", route="/api/v1/chats", http_status=202,
        job_id=job.id, bot_id=bot_id, integration_id=token.integration_id,
        status="pending", member_roles=[user.role for user in req.users],
        accepts_run_credentials=False,
    )
    return {"job_id": job.id, "status": "pending"}


@router.post("/api/v1/users/search")
async def search_user(
    req: UserLookupRequest,
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    bot_id = req.bot_id or (token.bot_id if token else None)
    if bot_id is None:
        raise HTTPException(
            422, "Specify bot_id"
        )
    async with db.Session() as session:
        if token and not await allows_notification(
            session, token, bot_id, None, user_targeted=True
        ):
            raise HTTPException(403, "System is not authorized to search users on this BotX")
        bot = await session.get(Bot, bot_id)
    if not bot or not bot.enabled or not bot.cts_url or not bot.secret_key:
        raise HTTPException(404, "Bot not found or not connected")
    try:
        async with botx_client.BotXClient(
            bot_id=bot.id, cts_url=bot.cts_url, secret_key=bot.secret_key
        ) as client:
            if req.email is not None:
                result = await client.find_user_by_email(req.email)
            else:
                result = await client.find_user_by_ad(req.ad_login, req.ad_domain)
    except botx_client.BotXClientError as exc:
        raise HTTPException(502, "Could not search user through BotX") from exc
    return {"user": result}


@router.post(
    "/api/v1/work-requests", status_code=202,
    openapi_extra={"requestBody": {"required": True, "content": {"application/json": {
        "schema": StartWorkRequest.model_json_schema(ref_template="#/paths/~1api~1v1~1work-requests/post/requestBody/content/application~1json/schema/$defs/{model}"),
    }}}},
)
async def start_work(
    request: Request,
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    # FastAPI's default validation errors can include raw submitted input.
    try:
        data = StartWorkRequest.model_validate_json(await request.body())
    except ValidationError:
        credential_trace.trace("gateway_work_rejected", http_status=422, reason="invalid_request")
        raise HTTPException(422, "Invalid work request") from None
    try:
        return await work_requests.start(data, token)
    except HTTPException as exc:
        credential_trace.trace("gateway_work_rejected", http_status=exc.status_code, launch_key=data.launch_key)
        raise


@router.get("/api/v1/work-requests/{request_id}")
async def get_work(
    request_id: uuid.UUID,
    token: NotificationToken | None = Depends(authorized_notification),  # noqa: B008
):
    if token is None:
        raise HTTPException(401, "Integration token required")
    async with db.Session() as session:
        work = await session.get(WorkRequest, request_id)
        if not work or work.integration_id != token.integration_id or not await has_system_link(
            session, token, work.internal_bot_id,
        ):
            raise HTTPException(404, "Work request not found")
        return work_requests.public_status(work)
