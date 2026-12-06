# Фреймворк шаблонов ботов

Документы для разработки, настройки и сопровождения шаблонов внутренних ботов eXpress BotX.

## С чего начать

- [Архитектура и жизненный цикл сообщения](architecture.md) — путь от webhook BotX до ответа и фоновых задач.
- [API шаблона и события](templates.md) — `BaseBot`, `HandlerRequest`, команды, хуки групповых сообщений и каталог команд.
- [Доступ и безопасность](access-and-security.md) — grants, особенности групп, секреты и границы доверия.
- [Внешние подключения и работы](integrations-and-work.md) — REST/A2A для шаблонов и API запуска групповой работы.
- [Разработка и эксплуатация](development.md) — добавление шаблона, локальный запуск и проверка.

## Контракты проекта

Подробные контракты остаются в исходном коде и профильной документации. Этот раздел объясняет, как их использовать.

- [REST-коннекторы и боты](../bot-connectors.md)
- [Авторизация внешних систем](../external-systems/authorization.md)
- [Уведомления и API-ключи интеграций](../notifications-contract.md)
- [Контракт A2A Почемучки](../a2a-pochemuchka-contract.md)
- [Сборка и развёртывание](../deployment.md)

Источники реализации: `src/gateway/bots/base.py`, `src/gateway/backend/integrations.py`, `src/gateway/backend/bot.py`, `src/gateway/runtime/dispatch.py`, `src/gateway/worker.py` и `src/gateway/services/work_requests.py`.
