# eXpress Bot Gateway

FastAPI/PostgreSQL gateway for eXpress BotX. Register bot accounts in the admin page; credentials are stored in PostgreSQL and loaded into pybotx's runtime account provider. BotX credentials stay on the server. User grants are scoped to an internal bot. Group mentions are callable by any participant; grants restrict personal bot access.

## Run

```sh
cp .env.example .env
docker compose up --build
```

Open `/` for the admin page and sign in with `GATEWAY_ADMIN_TOKEN`. The token must contain at least five characters. If it is empty, the admin API stays disabled. The admin page uses a 12-hour HttpOnly session cookie. Set `GATEWAY_ADMIN_COOKIE_SECURE=true` when HTTPS terminates before this service so browsers send the cookie only over HTTPS; it defaults to `false` for the included HTTP Compose setup. Existing API integrations can continue using `X-Admin-Token`. Health endpoints are `/health/` and `/health/ready`.

The Compose stack binds the admin UI to `127.0.0.1` by default (`GATEWAY_BIND_ADDRESS`, `GATEWAY_HTTP_PORT`). Put it behind a TLS reverse proxy before exposing it to a network. Certificate verification is enabled by default for BotX, REST, A2A and LLMs. Set `GATEWAY_BOTX_VERIFY_TLS=false` explicitly to skip verification for BotX, `GATEWAY_EXTERNAL_VERIFY_TLS=false` for every REST and A2A connection, and `GATEWAY_AGENT_LLM_VERIFY_TLS=false` for LLMs, including connections with a saved CA bundle. External systems and LLMs otherwise use their saved TLS settings. `GATEWAY_ADMIN_READONLY_TOKEN` allows safe (GET/HEAD) admin calls without granting write access. `GET /metrics` returns Prometheus metrics: queue sizes by status (`gateway_queue_items` for jobs, agent events, agent actions and agent tasks), outbound HTTP counters and histograms (`gateway_http_requests_total`, `gateway_http_request_duration_seconds`), ingress drops, LLM errors, worker heartbeats/restarts (`gateway_worker_last_heartbeat_timestamp_seconds`, `gateway_worker_restarts_total`), the worker failure gauge (`gateway_worker_failed`), chat reconciliation (`gateway_chat_reconcile_total`), retention (`gateway_retention_deleted_total`), and the legacy `gateway_pending_jobs` gauge. It accepts the admin token, the read-only token, or `GATEWAY_METRICS_TOKEN`. Set `GATEWAY_SECRET_ENCRYPTION_KEY` to encrypt stored credentials; see `.env.example`.

`GATEWAY_BOT_ACCOUNTS_JSON` is supported only as a legacy startup import. Add new bot accounts from the admin page with the `bot_id`, `cts_url`, `secret_key`, and name issued when the bot is registered in the eXpress admin console.

## pybotx integration status

`src/gateway/backend/bot.py` uses pybotx's `BotAccountProvider` snapshot so newly registered credentials apply without restarting the process. It deduplicates events, persists authorized personal messages (and group messages when history is enabled), answers personal chats, and routes group messages to the selected template, with default replies for structured contact mentions, replies to the bot, and slash commands. Personal messages and text addressed to the bot in a group require the user's `use` grant. A template can require the same grant for its group commands. Use `allowed_data=all` in eXpress admin.

The main app mounts the documented pybotx routes and runs a PostgreSQL polling worker that sends queued notification messages through the gateway's own BotX client (`src/gateway/backend/botx_client.py`); message and summary replies still go through pybotx's `Bot.send_message`. `gateway.backend.bot` supplies the shared collector and Bot instance.

## Структура кода

```
src/gateway/
├── main.py      — ASGI entry point (uvicorn gateway.main:app) и re-export API
├── app.py       — composition root: lifespan, подключение роутеров, bootstrap
├── db.py        — engine и фабрика сессий (без циклических импортов)
├── security.py  — админ/notification-аутентификация, сессии и throttling
├── schemas.py   — Pydantic-модели запросов
├── worker.py    — BaseWorker → SupervisedWorker → JobWorker
├── routers/     — FastAPI APIRouter по доменам: bots, internal_bots, agents,
│                  llms, grants, integrations, inbound, messages, system
├── services/    — доменные операции: agents, bots, bootstrap, identity,
│                  integrations, internal_bots, messages, work_requests
├── runtime/     — dispatch входящих сообщений, обработка очереди jobs,
│                  retention
├── backend/     — ядро: модели БД, BotX-клиент, агенты, LLM, поручения ML Portal
├── frontend/    — статика админки (admin.html / admin.css / admin.js)
└── bots/        — шаблоны ботов и BaseBot (echo, example, kopatych,
                   change-management)
```

`main.py` намеренно остаётся тонкой точкой входа: исторические импорты
`gateway.main.*` сохранены для uvicorn, деплой-манифестов и тестов, а логика
живёт в роутерах, сервисах, `runtime` и воркере.

Новых ботов кладут в `src/gateway/bots/` рядом с `example.py` и подключают в `src/gateway/bots/__init__.py`; механика ML Portal (legacy-поручения Копатыча) живёт в `src/gateway/backend/assignments.py`, а wire-модели и клиент — в `src/gateway/backend/portal.py`. Канонический путь новых поручений — A2A-агент; см. [архитектуру](docs/bot-framework/architecture.md#канон-и-легаси).

## Local BotX emulator

```sh
make botx-emulator-up
make botx-send
make botx-send CHAT_TYPE=group MENTION=0 MESSAGE='/ping'
make botx-send CHAT_TYPE=group MENTION=0 MESSAGE='Сообщение для истории'
make botx-send CHAT_TYPE=group MENTION=1 MESSAGE='Привет, бот'
docker compose --profile botx-emulator logs --tail=50 botx-emulator
```

The first command starts the emulator and registers **BotX Emulator**, an Echo bot with a dedicated test user. `make botx-send` sends `/ping` to its personal chat by default. In a group, `/ping` produces `pong`, plain text is stored in chat history, and a structured mention routes the text to the bot. Echo with no assigned agent replies that it only accepts commands. `202 Accepted` acknowledges the incoming message. Look for `Ответ бота в чат` in the emulator logs to see the outgoing message and its `sync_id`.

Use the bot's outgoing `sync_id` to simulate a reply in the same group. Leave `MENTION` unset to attach only the reply entity. Other group messages include a bot mention by default. Set `MENTION=0` to send without it.

```sh
make botx-send CHAT_TYPE=group REPLY_TO='<bot message sync_id>' MESSAGE='Ответ боту'
```

Override `CHAT_ID`, `USER_HUID`, or `BOT_ID` as needed. The bot must have groups enabled, and the sender needs a `use` grant for text addressed to the bot. The emulator registers this grant for its default test user.

The emulator listens at `http://botx-emulator:8085` inside Compose. Its `POST /simulate/message` endpoint accepts JSON with the same fields as the Make target, using lowercase names, `text` for the message and a boolean `mention`. It signs calls to the gateway with the emulator's key and logs message payloads, responses, and delivery callbacks to Docker. The named volume preserves the signing key. Added test chats are held in memory.

The image runs as an unprivileged user. If the emulator volume was created by an older image that ran as root, hand it over once:

```sh
docker compose --profile botx-emulator run --rm --user root --no-deps botx-emulator chown -R 10001:10001 /var/lib/botx-emulator
```

## Send messages and notifications

The full contract — authorization, routing rules per BotX route, responses and delivery semantics — is documented in [docs/notifications-contract.md](docs/notifications-contract.md). To check a connection manually, press **Отправить сообщение** on the BotX card in the admin page: the dialog asks for the user's email and the text, and the gateway enqueues a personal message through that connection.

In **Внешние системы**, register the sender and add a route through the BotX connection it should use. To issue an API key, press **Выпустить API-ключ**, choose the purpose (**Уведомления и сообщения** or **События поручений**) and limit it to one BotX route — the recommended binding for notification keys; the full key is shown once. The same call over the API is `POST /api/v1/admin/notification-integrations/{id}/tokens` with the admin credentials and JSON `{"bot_id":"<BotX UUID>","purpose":"notification"}` (omit `bot_id` for a legacy system-wide key). Store the API key returned in the `token` field in the sending service. A route-scoped key sends only through its BotX and does not require `bot_id`; a system-wide key works with any configured route when the sender supplies `bot_id`. One system may hold routes to several BotX connections; each route keeps its own chat allowlist.

Existing callers can still use the environment-wide `GATEWAY_NOTIFICATION_TOKEN`, `X-Admin-Token` or an admin session. The environment-wide API key works across connected bots.

```sh
curl -X POST "$GATEWAY_URL/api/v1/messages" \
  -H "X-API-Key: $INTEGRATION_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"bot_id":"123e4567-e89b-12d3-a456-426655440000","chat_id":"123e4567-e89b-12d3-a456-426655440001","text":"Deployment complete"}'
```

For a personal notification, send the user's HUID and the route's API key. The gateway reuses the personal chat recorded by BotX ingress, looks it up on CTS if needed, and creates it when CTS reports it missing. You can still supply `email` for CTS identity lookup. The `202` response includes the resolved `user_huid` and the initially selected `chat_id`.

```sh
curl -X POST "$GATEWAY_URL/api/v1/notifications" \
  -H "X-API-Key: $BOTX_ROUTE_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"user_huid":"123e4567-e89b-12d3-a456-426655440001","text":"Deployment complete"}'
```

Routes with a chat allowlist apply to explicit `chat_id` sends. Personal notifications require a route without a chat allowlist. The gateway returns `202 Accepted` with a `job_id` and status `pending`. The worker sends through BotX and checks chat availability every `GATEWAY_CHAT_RECONCILE_SECONDS` seconds. If a personal chat becomes unavailable, the worker resolves the user's current chat on its next delivery attempt.

Notifications are delivered **only to the user's personal chat with the bot** — the BotX notification API used here targets a chat between the bot and one user. `POST /api/v1/messages` and `POST /api/v1/notifications` require exactly one destination:

- `chat_id` must reference a personal chat of this bot already known to the gateway (a chat becomes known through BotX ingress or a previous personal notification); group chats are rejected with `422`, unknown chats with `404`. For a known chat, `POST /api/v1/chats/{chat_id}/messages` takes `text` in the body.
- `run_id` selects the bot of an active assignment belonging to the integration and sends the message to its author's personal chat.
- `user_huid` or `email` sends to the specified user's personal chat.

The `202` response of a user-targeted send includes the resolved `user_huid` and the selected `chat_id`. Routes with a chat allowlist apply to explicit `chat_id` sends; user-addressed notifications (`user_huid`, `email`, `run_id`) require a route without a chat allowlist. The gateway returns `202 Accepted` with a `job_id` and status `pending`. The worker sends through BotX and checks chat availability every `GATEWAY_CHAT_RECONCILE_SECONDS` seconds. If a personal chat becomes unavailable, the worker resolves the user's current chat on its next delivery attempt.

Use `GET /api/v1/messages/123` with the same API key to read the current `status` and number of `attempts`. `completed` means BotX confirmed the send. `failed` means all three attempts failed. The existing `/api/v1/notifications` URLs still work. Each POST creates a new job. If BotX accepted a message but its confirmation timed out (the send may already be in the chat), the job is recorded as `uncertain` and is never retried automatically; the operator can reconcile it from the delivery log.

`POST /api/v1/chats` queues a group-chat creation on behalf of an internal bot: pass `chat_name` and `users`, each with a `mail` from the eXpress directory and a `role` of `admin` or `user`. The request is accepted only with a route-scoped integration key whose BotX connection has an internal bot — the key determines the BotX; the admin token is not accepted. The whole request JSON is stored in the job and later in the chat record (`metadata["chat_settings"]` of incoming messages), the worker resolves the mails on CTS, creates the chat, appoints `admin` members as chat administrators, and retries with a growing pause while BotX is unavailable (authorization failures fail immediately). The response is `202` with a `job_id`; poll `GET /api/v1/messages/{job_id}` for the `chat_id`, members and delivery status.

## Requests from bots to external systems

Register a stable slug and choose REST or A2A under **Внешние системы**. REST connectors define API operations in Python and use the address and credentials saved in the admin page. A new A2A agent takes its address and Bearer token from the external system. See the [connector and bot developer guide](docs/bot-connectors.md) for a complete example.

Existing templates that use a per-bot external-system link can continue reading `request.external_system`. The link is independent of incoming BotX notification routes.

## Bot behavior templates

See the [bot framework guide](docs/bot-framework/README.md) for the architecture, template API, access rules and development workflow.

Each internal bot stores a `template_id`. Create the bot and select its BotX connection under **Внутренние боты**. Grant users personal chat access in the same section. A connection without a handler can send messages through outbound routes. The incoming BotX request is authenticated by pybotx; the worker uses the verified BotX id to find the linked internal bot and dispatch the message to its template. The admin API accepts only a registered template id and cannot import arbitrary Python modules.

The built-in `echo` template provides `/help` and answers `/ping` with `pong`; `example` in `src/gateway/bots/example.py` is a documented reference bot. Ordinary text is handled by `BaseBot.on_message`: it routes the message to the bot's assigned agent (see the AI section) and answers that it only takes commands when no agent is assigned. A template can override `on_message` to process text itself. To add a new bot, create `src/gateway/bots/welcome.py`:

```python
from gateway.backend.integrations import HandlerRequest, HandlerResult

from gateway.bots.base import BaseBot, command, register_template


@register_template(
    "welcome",
    name="Welcome Bot",
    description="Отвечает на приветствие.",
)
class WelcomeBot(BaseBot):
    @command("/hello", "Поздороваться")
    async def hello(self, request: HandlerRequest) -> HandlerResult:
        return HandlerResult(text=f"Привет, {request.user_id}!")
```

Connect the module in `src/gateway/bots/__init__.py` so the registration runs at import:

```python
from . import change_management, echo, example, kopatych, welcome  # import = template registration
```

Then rebuild/redeploy the app. The registered class and commands appear in `GET /api/v1/admin/bot-templates`; select the template on a BotX account in the admin page. Template IDs are stable bindings stored in PostgreSQL, while the code implementation comes from the currently deployed registry. If a selected id is missing after deployment, the bot list reports `template_status: "unavailable"`. The worker skips commands and handles ordinary text with the base hooks until an administrator selects an available template.

Commands inherit from base classes. A decorated method with the same command name replaces the inherited command; an ordinary Python method override can replace its inherited implementation. `/summary` keeps the legacy history summary behavior when the selected template does not declare that command. A template that explicitly declares `/summary` takes precedence; the legacy fallback remains group-only and honors the chat history setting.

## Permissions

The admin UI grants a user `use` access per bot. Email addresses resolve through BotX to the user's stable HUID; an AD account must include both AD login and AD domain; HUID can also be provided directly. Personal messages are accepted only from users with a matching grant. Group invocation policy remains open by design per the project requirement. Never expose the admin API directly without a strong token and TLS.

Production release and deployment instructions: [docs/deployment.md](docs/deployment.md).

Group message delivery depends on the eXpress bot card: add the bot to the chat and set the available message types (`allowed_data`) to `all`. The gateway stores received group messages when group history is enabled for the internal bot and the chat has history enabled. Templates can override `on_group_message` to inspect ordinary group messages (it returns nothing by default), `on_mention` for structured bot mentions, and `on_reply` for replies whose `reply.author_id` matches the bot ID; decorated commands take priority. `HandlerRequest.metadata` contains `is_mentioned`, `is_reply_to_bot`, the reply's author, message ID and body, plus the sender's directory `sender_name` and device `sender_timezone` (both `null` when eXpress sent none). Direct messages continue to use `on_message`. The platform only delivers messages permitted by its bot settings; it does not provide earlier chat history through this handler.

`GET /api/v1/chats/{chat_id}/messages?run_id=<uuid>&limit=50` returns stored messages from the assignment's source chat, including ordinary group messages from users without permission to run Kopatych. It requires an integration API key, enabled history, and a chat marked as available in the gateway. The endpoint reads from the gateway database. The stored copy does not track user edits or deletions.

## Копатыч и ML Portal

Обычный текст больше не создаёт поручения: сообщения всегда уходят агенту,
назначенному боту, а бот без агента отвечает, что принимает только команды
(раздел «AI» ниже). Новые поручения отправляйте агентом через исполнителей
A2A. Ниже — контракт уже существующих запусков: доставка событий, ответы на
уточнения и отмена.

Для сопровождения существующих поручений используется привязка внешней системы
Почемучки к боту **Копатыч** (`kopatych`) и его BotX-аккаунту. Адрес REST-коллекции
поручений заканчивается на `/api/v1/integrations/assignments`. При обращении
к устаревшему `durable-runs` клиент пишет предупреждение, а сохранённый
Bearer-токен должен иметь доступ к этим запускам. Настройка новых подключений
описана в [A2A-контракте Почемучки](docs/a2a-pochemuchka-contract.md).

Прежде поручение принималось текстом: в личном чате — от пользователя с доступом
к боту, в группе — по структурированному упоминанию BotX. Цитата из сообщения,
на которое отвечает пользователь, передавалась в портал как справочный
контекст. Для групп используйте бота в чатах, которым можно показывать
результаты поручений. Копатыч публикует ответы BotX v4 на исходное сообщение.

Чтобы ответить на уточнение, автор поручения отвечает именно на сообщение
Копатыча с вопросом. Для логического ответа используются «да» и «нет».
Команда `/cancel` ответом на последнее сообщение о поручении или его
уточнение отменяет запуск. Обычные сообщения в группе без упоминания
остаются без ответа.

Gateway сохраняет собственный `request_id`, автора, чат и исходное
сообщение до вызова портала. После приёма поручения дописывает внешний
`run_id`, уникальный в пределах внешней системы.

Для push выдайте Почемучке отдельный API-ключ: в диалоге **Выпустить API-ключ**
выберите назначение **События поручений (Копатыч)** или вызовите
`POST /api/v1/admin/notification-integrations/{id}/tokens` с телем
`{"purpose":"assignment_events"}`. Такой ключ действует на всю внешнюю систему
и не привязывается к маршруту BotX. Настройте в Почемучке адрес
`POST /api/v1/integrations/assignments/events` и передачу ключа в заголовке `X-API-Key`.
После настройки отправителя установите `GATEWAY_KOPATYCH_DELIVERY_MODE=push`.
Gateway сохраняет событие и ставит отправку в исходный чат в очередь до
ответа `202`. Повтор callback с тем же событием не создаёт новую отправку.

По умолчанию работает `poll` для совместимости с порталом, который
отдаёт события через `GET /{run_id}/events`. Режим сохраняется в каждом
поручении. При сбое между отправкой в BotX и сохранением её идентификатора
доставка может повториться в обоих режимах.

## AI: LLM-подключения и агенты

В разделе **LLM-подключения** вкладки **AI** укажите название, адрес API, имя модели и ключ.
Подходит базовый адрес LiteLLM из ML Portal, включая префикс прокси, либо полный URL
`/chat/completions`. Шлюз отправляет ключ по схеме ML Portal в `X-Litellm-Api-Key` без префикса.
Для провайдера, которому нужен `Authorization: Bearer <ключ>`, выберите тип «OpenAI-совместимый».
Коннекторы и проверка связи перенесены из ML Portal: «Проверить связь» отправляет короткий
запрос тем же адаптером, которым пользуется агент; ответ `429` считается доступностью
(маршрут, модель и ключ действительны). Ключ хранится на сервере и не показывается обратно.
Агент использует подключение сразу после сохранения — перезапуск не нужен.

В **Агенты** создайте «мозг» бота по [CLOUDS_TZ.md](CLOUDS_TZ.md) и контракту
[CONTRACT.md](CONTRACT.md): выберите LLM, вставьте промпт (одно большое поле, текст хранится
целиком), при желании укажите внешнюю систему Почемучки для поручений. Бот не отвечает
сразу: сообщение пользователя, таймер и результат поручения попадают в долговечную очередь
диалога, агент обрабатывает события по очереди и решает, что ответить, когда проснуться
снова и что поручить Почемучке. Агент отвечает на исходное сообщение через BotX. Если
`reply_event` возвращает HTTP 404, шлюз отправляет ответ отдельным сообщением в тот же чат.
В группе агент реагирует на упоминания и ответы на свои сообщения.

С каждым сообщением eXpress передаёт имя пользователя из каталога (`username` в колбэке;
отдельных полей имени и фамилии в BotX нет) и часовой пояс устройства. Шлюз сохраняет имя
у сообщения (`sender_name` в истории и тест-чате, `/summary` подписывает реплики именем) и
передаёт агенту в последнем сообщении конверта: `sender` (`huid`, `name`, в группе —
`mention`), `now` (UTC) и `now_local` (дата, время и день недели в поясе собеседника, без
пояса устройства — `GATEWAY_KOPATYCH_TIMEZONE`). Если в колбэке имени не было, шлюз
запрашивает его один раз у CTS (`GET /api/v3/botx/users/by_huid`, таймаут 5 секунд) и не
блокирует событие при ошибке. Упоминание — это тег pybotx `<embed_mention>USER:{huid}:{имя}</embed_mention>`:
модель вставляет готовую строку `sender.mention` в `message`, а `send_message`/`reply_message`
развёртывают её в настоящее упоминание eXpress. Теги упоминаний, созданные моделью
самостоятельно, из ответа вырезаются; в личных чатах упоминания не предлагаются.

Во вкладке **Внутренние боты** выберите подключение BotX, бэкенд команд и агента для текста.
Бэкенд получает зарегистрированные команды со слэшем. Обычные сообщения обрабатывает
назначенный агент. Если агент не выбран, бот отвечает, что принимает только команды.
Один агент привязывается к одному боту. Для личных чатов выдайте доступы.
Через API агент выбирается полем `agent_id` в
`POST/PUT /api/v1/admin/internal-bots/{id}` или `internal_bot_id` в
`PUT /api/v1/admin/agents/{id}`.

Агент использует выбранное LLM-подключение из БД. Если подключение не выбрано,
проход завершается ошибкой настройки в журнале агента.

Для поручений создайте внешнюю систему типа **A2A** с полным адресом приёма
(`https://<портал>/api/v1/a2a/tasks` для Почемучки) и настройте
[авторизацию внешней системы](docs/external-systems/authorization.md). Затем добавьте
в её карточке исполнителей A2A. У исполнителя укажите
название, слаг и описание возможностей: адрес и авторизацию он наследует от системы,
а слаг (чистая строка из латиницы, цифр и дефисов — точки и пробелы заменяются на дефисы)
передаётся в теле поручения полем `agent`, чтобы внешняя система знала выбранного
исполнителя. Разные исполнители одной системы различаются слагом. В карточке локального
агента выберите разрешённых исполнителей: шлюз добавляет к системному промпту их имена,
описания и идентификаторы при каждом проходе, а модель выбирает одного в `task.target`.
Агенты A2A видны только у систем типа A2A; смена типа на REST удаляет их — шлюз спросит
подтверждение (через API это флаг `delete_a2a_agents`).

В теле поручения поле `user` несёт данные пользователя, от имени которого оно отправлено:
`clouds` (huid), `name` (имя из каталога eXpress), `ad_login` и `ad_domain`, `timezone`
(пояс его устройства) и `mail` — последний появляется после связывания личности через CTS.
`data.timezone` остаётся поясом шлюза (`GATEWAY_KOPATYCH_TIMEZONE`).

Получив `HTTP 202` с тем же `task_id`, шлюз опрашивает `GET /api/v1/a2a/tasks/{task_id}`
на адресе исполнителя с авторизацией внешней системы.
Терминальный результат пробуждает локального агента. Поле `result` из ответа на GET
передаётся локальному агенту в исходном JSON-формате. Интервал опроса задаёт
`GATEWAY_AGENT_TASK_POLL_SECONDS` (по умолчанию 5 секунд). Ошибка опроса видна
в журнале. Повтор действия возобновляет GET по тому же task_id.

Для чатов со старой настройкой временных креденшелов шлюз передаёт их в теле поручения
полем `credentials` — только шифротекстом. Креденшел хранится в мете чата
(`chats.settings.a2a_run_credentials`) и зашифрован ключом `GATEWAY_SECRET_ENCRYPTION_KEY`;
при каждой отправке (включая повтор того же `task_id`) он заново шифруется ключом,
выведенным из интеграционного токена A2A-подключения, и привязывается к `task_id`.
Такой креденшел действует только в рамках одного рана и перекрывает хранимые креды
портала для источника с тем же слагом. Повреждённая мета чата или подключение без
Bearer-токена завершают поручение ошибкой `run_credential_invalid` без обращения к порталу.

В логах шлюза на уровне INFO запись `A2A task not queued` показывает, почему проход
не создал поручение. `A2A task queued` означает сохранение поручения в БД.
Дальше `A2A submission started` отмечает запуск доставки, `A2A request POST` — передачу
собранного HTTP-запроса клиенту, а `A2A submission recorded` — запись исхода в БД.
Ошибка настройки подключения помечается `stage=resolve_connection` и `http_status=None`.
С `GATEWAY_LOG_LEVEL=DEBUG` записи `A2A HTTP` показывают параметры транспорта и размер
сообщений. Записи `LLM HTTP` могут содержать заголовки и тела запросов и ответов.
Поле `exchange_id` связывает HTTP-запрос и ответ, `pass_id` связывает проход модели
с постановкой поручения.

Через API добавление исполнителя выполняется через
`POST /api/v1/admin/notification-integrations/{id}/a2a-agents`, а список разрешённых
исполнителей задаётся полем `a2a_target_ids` при создании или обновлении локального агента.
Пустой список отключает делегирование. Для существующих агентов прежняя настройка
остаётся активной до сохранения списка исполнителей. Сохранённое поручение закреплено
за выбранным адресом. Если адрес изменится до отправки, шлюз отметит ошибку доставки.

Промпт хранится версиями: каждое сохранение создаёт ревизию с автором и временем,
начатые проходы продолжают работать на своей ревизии. Если промпт уже изменил кто-то
другой, редактор сохранит ваш текст и покажет актуальную версию — после сверки сохраните
снова. Через API изменение промпта передаётся с `expected_revision`; при расхождении
шлюз отвечает `409` с `current_revision` и `current_prompt`.

Журнал агента показывает причину пробуждения, ревизию, решения и доставку. Неудачное
событие можно обработать заново (`POST /api/v1/admin/agents/{id}/events/{event_id}/retry`),
неудачное действие — повторить (`…/actions/{action_id}/retry`). Отправка в BotX с
неподтверждённым результатом помечается как «Не подтверждено» и не повторяется
автоматически: повтор может дублировать сообщение. Поручение Почемучке идемпотентно по
`task_id`, поэтому при сбое оно отправляется повторно без дублирования работы.


### Запуск работ из ченжменеджмента

Примените миграцию `0021_work_requests`, задайте `GATEWAY_SECRET_ENCRYPTION_KEY` и
выберите шаблон **Ченжменеджмент** для внутреннего бота с включёнными группами.
Назначьте боту локального агента и настройте для него или бота подключение к Почемучке
по HTTPS с проверкой сертификата и авторизацией Bearer. Если у агента настроен список
исполнителей, для работ доступны исполнители, наследующие это подключение.
Для входящего вызова выпустите
`X-API-Key` на маршрут бота без списка разрешённых чатов.

`POST /api/v1/work-requests` принимает такой JSON.

```json
{
  "launch_key": "CHG-42-execution-1",
  "external_id": "CHG-42",
  "chat_name": "Работы по CHG-42",
  "users": [
    {"mail": "owner@example.org", "role": "admin"},
    {"mail": "observer@example.org", "role": "user"}
  ],
  "credentials": [
    {"source_slug": "change-management", "auth_type": "bearer", "payload": {"token": "<temporary-token>"}}
  ]
}
```

`external_id` — идентификатор заявки. `launch_key` — идентификатор одного запуска в
пределах интеграции. Повтор с тем же ключом и теми же параметрами запуска возвращает
существующий запрос. Новый запуск по той же заявке требует нового ключа.
`source_slug` должен совпадать со слагом источника данных на стороне Почемучки.
Для MCP в режиме `direct` укажите в `payload.header` имя заголовка, который ожидает
MCP-сервер, например `X-Action-Token`. В этом режиме слаг должен совпадать со слагом
экземпляра MCP-провайдера.

Ответ `202` и `GET /api/v1/work-requests/{request_id}` возвращают `request_id`,
`status`, `chat_id` и `error`. После создания чата и назначения администраторов
статус становится `active`. При окончательной ошибке запуска статус становится `failed`.

Администратор работ может написать `/work Проверь статус заявки` или обратиться к боту
через упоминание с обычным разрешением `use`. Бот передаёт поручение назначенному
агенту. Воркер добавляет зашифрованные креды при отправке в Почемучку. Команда `/close`
переводит запрос в `closed` и блокирует последующие выдачи секрета, в том числе при
повторах. Зашифрованные креды остаются в БД. Внешняя система отзывает токен, в том
числе для уже запущенных ранов.

Для диагностики включите `RUN_CREDENTIAL_TRACE=1` в окружении API и воркеров
шлюза и ML Portal. Ищите `run_credential_trace` в логах уровня INFO.

- Свяжите приём запроса, запись в БД и создание чата по `work_request_id` и `job_id`.
- Свяжите отправку поручения с приёмом в портале по `task_id`. Сравните `blob_fp`
  одного POST и `token_fp` после расшифровки с исходным `token_fp`.
- В портале найдите загрузку по `a2a_key` и вызов MCP по `run_id`. Запись
  `portal_mcp_override_lookup` покажет, совпал ли слаг. В `portal_mcp_post`
  проверьте отпечаток значения нужного заголовка и найдите HTTP-статус по
  `request_id` в `runtime_mcp_http_attempt_response`.

Отпечаток — первые 12 шестнадцатеричных символов SHA-256. Трассировка выводит
имена полей и заголовков, статусы и идентификаторы. Значения токенов, шифротекст
и содержимое пользовательских сообщений в эти записи не попадают.
После диагностики уберите `RUN_CREDENTIAL_TRACE` из окружения.
