# API шаблона и события

Реализация API находится в [`src/gateway/bots/base.py`](../../src/gateway/bots/base.py), типы запроса и результата — в [`src/gateway/backend/integrations.py`](../../src/gateway/backend/integrations.py). Рабочий пример — [`src/gateway/bots/example.py`](../../src/gateway/bots/example.py).

## Регистрация класса

```python
from gateway.backend.integrations import HandlerRequest, HandlerResult
from gateway.bots.base import BaseBot, command, register_template


@register_template("welcome", name="Приветствие", description="Пример команд.")
class WelcomeBot(BaseBot):
    @command("/hello", "Поздороваться")
    async def hello(self, request: HandlerRequest) -> HandlerResult:
        name = request.metadata.get("sender_name") or "друг"
        return HandlerResult(text=f"Привет, {name}!")
```

`template_id` — постоянный слаг из строчных латинских букв, цифр, `_` или `-`, длиной до 64 символов. Он хранится у внутреннего бота в БД. Не меняйте его при переименовании бота. `name` и `description` отображаются в каталоге шаблонов. Импорт класса должен быть добавлен в `src/gateway/bots/__init__.py`.

Команды объявляются асинхронными методами с `@command("/name", "Описание")`. Допустимы строчные латинские буквы, цифры, `_` и `-` после слэша. Имя нормализуется в нижний регистр. Декоратор может содержать `external_system="slug"` и `protocol="rest"` или `"a2a"`. Декорированная команда попадает в каталог и становится доступной для вызова в чате.

Обработчик возвращает `HandlerResult`, строку или `None`. Строка превращается в `HandlerResult(text=...)`, `None` — в пустой результат без ответа. Ошибка или `HandlerResult` с неуспешным статусом провоцирует ошибку задания и retry worker. Не делайте необратимую запись во внешнем сервисе без идемпотентного ключа, например `request.message_id`, поскольку сообщение может быть обработано повторно.

## Меню eXpress и кнопки под сообщением

`BaseBot.native_commands()` формирует штатное меню для `GET /status` из команд активного шаблона с учётом типа чата и права `use`. `BaseBot.command_help()` форматирует каталог для справки и выделяет имена команд инлайн-кодом.

Для действий, связанных с конкретным сообщением, верните `self.bubble_reply()`. Каждый кортеж задаёт один ряд кнопок. Так команда `/help` в шаблоне Example добавляет к справке два действия.

```python
from pybotx import Button

return self.bubble_reply(
    self.command_help(),
    (Button(label="Поздороваться", command="/hello"), Button(label="Тип чата", command="/chat")),
)
```

Нажатие приходит через обычный командный маршрут. Кнопка может передать параметры в `Button(data={...})`. При изменении состояния сверяйте отправителя, чат и исходное сообщение с собственной записью.

## `HandlerRequest`

| Поле | Содержание |
| --- | --- |
| `bot_id` | UUID учётной записи BotX |
| `chat_id` | UUID чата BotX |
| `chat_type` | `personal` или `group` |
| `user_id` | HUID отправителя в виде строки |
| `message_id` | BotX `sync_id` |
| `text` | Текст сообщения |
| `command` | Нормализованная команда или `None` |
| `metadata` | Признаки события и дополнительные поля, см. ниже |
| `context` | Дополнительный контекст, например части истории для legacy summary |
| `external_system` | Разрешённое для вызова подключение, если оно найдено |
| `internal_bot_id` | UUID внутреннего бота, если сообщение принято через него |
| `button_source_id` | BotX `source_sync_id` сообщения, на котором нажали кнопку, если он передан |
| `button_data` | Параметры кнопки BotX, если указан источник |

`metadata` включает `is_mentioned`, `is_reply_to_bot`, `reply`, `sender_name`, `sender_timezone`, `sender_ad_login`, `sender_ad_domain` и `chat_settings`; некоторые поля отсутствуют или равны `None`, если платформа их не прислала. `reply` содержит метаданные ответа BotX, включая автора и тело. Для обратной совместимости gateway удаляет из `chat_settings` устаревшее runtime-поле `a2a_run_credentials`, в том числе из ранее поставленных в очередь заданий. Остальные метаданные не являются доказательством прав.

Для объявленной команды вызовите `request.require_external_system()`, чтобы получить уже разрешённую систему или получить явную ошибку, если код вызван вне штатного маршрута.

## Хуки и приоритет команд

Переопределяйте `on_message` для собственного поведения обычного текста. Базовый вариант передаёт текст агенту, назначенному боту; если агента нет, штатная логика сообщает, что бот принимает только команды. `on_mention` и `on_reply` по умолчанию вызывают `on_message`. `on_group_message` по умолчанию молчит, но ingress передаёт ему обычные неадресованные сообщения групп. Такой вызов не требует `use` grant, поэтому фильтруйте текст явно, если ответ должен быть ограничен.

Команда приоритетнее всех хуков. Команды наследуются по MRO. Декорированный метод-потомок с тем же именем команды заменяет родительский, также можно заменить реализацию метода. Шаблоны должны осознанно вызывать `super()` при расширении родительского поведения.

## Флаги и методы работ

| Флаг / метод | Значение |
| --- | --- |
| `requires_grant_in_groups = True` | Требовать пользовательский `use` grant для slash-команд шаблона в группе |
| `needs_sender_identity = True` | Запрашивать перенос AD login/domain в запрос, когда ingress поддерживает эти данные |
| `legacy_summary = True` | Включить системную `/summary`, если шаблон не объявляет одноимённую команду |
| `supports_work = True` | Маркер поддержки внешнего запуска групповых работ в шаблоне |
| `prepare_work_chat(external_id, chat)` | Проверить/преобразовать параметры комнаты при запуске работы |
| `can_manage_work(members, user_id)` | Определить, может ли HUID давать задания или закрыть работу |
| `work_for_message(request)` | Получить безопасный `WorkContext` по BotX и чату, с `request_id`, `external_id`, `status`, `members` |
| `submit_agent_message(request, *, text=None)` | Передать исходный текст или явно заданный текст назначенному агенту |
| `submit_work_message(request, *, text=None)` | Передать текст активной работы назначенному агенту после проверки участника |
| `close_work(request)` | Закрыть активную работу при успешной проверке прав |

`requires_grant_in_groups` не добавляет грант всем участникам чата. Для `change-management` управление дополнительно ограничено ролью `admin` среди участников конкретной работы. Подробности запуска — в [интеграциях и работах](integrations-and-work.md).

## Каталог шаблонов

`template_catalog()` строится из импортированных модулей. Админский endpoint `GET /api/v1/admin/bot-templates` возвращает ID, имя, описание и команды. `@command`-описания используются в каталоге и в реализации `/help` шаблона Echo. Системная `/summary` отображается в каталоге при `legacy_summary=True`, если шаблон не объявил свою команду.
