from uuid import UUID

import httpx
import jwt
from pybotx.auth import build_botx_jwt_v2

from gateway import botx_emulator


async def test_emulator_rejects_unsigned_or_foreign_bot_tokens(monkeypatch, tmp_path):
    monkeypatch.setattr(botx_emulator, "KEY_FILE", tmp_path / "signing-key")
    transport = httpx.ASGITransport(app=botx_emulator.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://emulator") as client:
        assert (await client.get("/api/v3/botx/chats/list")).status_code == 401
        forged = jwt.encode({"iss": str(botx_emulator.BOT_ID)}, "another-secret", algorithm="HS256")
        assert (await client.get(
            "/api/v3/botx/chats/list", headers={"Authorization": f"Bearer {forged}"},
        )).status_code == 401
        # The right key minted for another CTS host must not be accepted either.
        other_cts = build_botx_jwt_v2(bot_id=botx_emulator.BOT_ID, bot_host="cts.other", secret_key=botx_emulator.signing_key())
        assert (await client.get(
            "/api/v3/botx/chats/list", headers={"Authorization": f"Bearer {other_cts}"},
        )).status_code == 401

        valid = {"Authorization": f"Bearer {botx_emulator.botx_token(botx_emulator.BOT_ID)}"}
        response = await client.get("/api/v3/botx/chats/list", headers=valid)
        assert response.status_code == 200, response.text
        assert response.json()["result"][0]["group_chat_id"] == str(botx_emulator.CHAT_ID)

        # Tokens are bound to the issuing bot: another bot sees only its own chats.
        other = UUID("c0b07000-0000-4000-8000-00000000000f")
        headers = {"Authorization": f"Bearer {build_botx_jwt_v2(bot_id=other, bot_host='botx-emulator', secret_key=botx_emulator.signing_key())}"}
        assert (await client.get("/api/v3/botx/chats/list", headers=headers)).json()["result"] == []
