# API contract for external systems

All paths are relative to the Clouds gateway base URL. Integration endpoints accept the integration API key in `X-API-Key`. A token scoped to a BotX route can omit `bot_id`. A system-wide token must provide it. Responses use JSON.

## Read chat messages

`GET /api/v1/chats/{chat_id}/messages?run_id={run_uuid}&limit=50`

Returns up to `limit` stored messages from the source chat attached to the active assignment. `run_id` is required. `limit` defaults to 50 and must be between 1 and 500. Chat history must be enabled.

```json
{
  "chat_id": "786f8b8e-3a44-4a20-b227-cc900605c88a",
  "messages": [
    {
      "message_id": "botx-message-id",
      "sender_id": "user-huid",
      "direction": "incoming",
      "text": "Hello",
      "created_at": "2026-11-28T10:00:00Z",
      "message_type": "text"
    }
  ]
}
```

Messages are stored when received by Clouds. This endpoint does not fetch history from BotX.

## Send a message or notification

`POST /api/v1/messages` and `POST /api/v1/notifications` accept the same body. Specify exactly one recipient selector: `chat_id`, `run_id`, `user_huid`, or `email`.

```json
{"bot_id":"123e4567-e89b-12d3-a456-426655440000","chat_id":"123e4567-e89b-12d3-a456-426655440001","text":"Hello"}
```

For an active assignment, `run_id` selects its BotX connection and original chat. If that chat is a group, Clouds mentions the assignment author before the message. Set `direct` to `true` with `run_id` to send to the author's personal chat instead. Personal recipients can also be selected with `user_huid` or `email`.

`POST /api/v1/chats/{chat_id}/messages` is the chat-specific form and accepts `text` plus optional `bot_id` in the body.

Successful sends return HTTP 202:

```json
{"job_id":123,"status":"pending"}
```

## Search for a user

`POST /api/v1/users/search` searches through the BotX connection selected by `bot_id`, or by the route-scoped token.

Search by email:

```json
{"bot_id":"123e4567-e89b-12d3-a456-426655440000","email":"person@example.org"}
```

Search by Active Directory login and domain:

```json
{"ad_login":"ivanov","ad_domain":"example.org"}
```

The request must include either `email` or both `ad_login` and `ad_domain`. BotX supports these searches. It does not provide a full-name search through its documented Users API. The response is `{"user": <BotX user object>}` or `{"user": null}` when no user matches. Returned fields follow BotX and may include `user_huid`, `name`, `email`, `ad_login`, and `ad_domain`.

## Errors

Clouds returns standard FastAPI JSON errors with a `detail` field. Common statuses are 401 for an invalid API key, 403 for a token without access to the BotX route or chat, 404 for missing records, 422 for invalid request data, and 502 when BotX cannot complete a user lookup.
