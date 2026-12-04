from __future__ import annotations

import json
import sqlite3
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import Chat, Message, Update, User

from bot.database import ROLE_OWNER
from bot.handlers import messages, triggers


class _AsyncCursor:
    def __init__(self, cur: sqlite3.Cursor) -> None:
        self._cur = cur

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    async def fetchone(self):
        return self._cur.fetchone()

    async def fetchall(self):
        return self._cur.fetchall()


class _AsyncConn:
    def __init__(self, raw: sqlite3.Connection) -> None:
        self._raw = raw

    async def execute(self, sql: str, params=()):
        return _AsyncCursor(self._raw.execute(sql, params))

    async def commit(self) -> None:
        self._raw.commit()


def _make_pm_update(uid: int, text: str, chat_id: int | None = None, chat_type: str = "private") -> MagicMock:
    up = MagicMock(spec=Update)
    u = MagicMock(spec=User)
    u.id = uid
    u.username = "owner"
    u.first_name = "Owner"
    chat = MagicMock(spec=Chat)
    chat.id = chat_id if chat_id is not None else uid
    chat.type = chat_type

    msg = MagicMock(spec=Message)
    msg.text = text
    msg.caption = None
    msg.photo = None
    msg.chat_id = chat.id
    msg.chat = chat
    msg.from_user = u
    msg.reply_text = AsyncMock()

    up.effective_user = u
    up.effective_chat = chat
    up.message = msg
    return up


class TestTriggersExecutionAndPmOwner(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.raw = sqlite3.connect(":memory:")
        self.raw.row_factory = sqlite3.Row
        self.raw.execute(
            "CREATE TABLE triggers (id INTEGER PRIMARY KEY AUTOINCREMENT, keyword TEXT NOT NULL, actions_json TEXT NOT NULL, created_by INTEGER NOT NULL)"
        )
        self.raw.execute(
            "INSERT INTO triggers (keyword, actions_json, created_by) VALUES (?, ?, ?)",
            ("dhruva logo", json.dumps(["<b>Hal: Logo Dhruva</b>\nhttps://s.id/dhruva-logo"]), 99999),
        )
        self.raw.commit()
        self.conn = _AsyncConn(self.raw)

    def tearDown(self) -> None:
        self.raw.close()

    async def test_owner_pm_executes_trigger_and_does_not_leak_non_trigger(self) -> None:
        db = MagicMock()
        ctx = MagicMock()
        ctx.application = MagicMock()
        ctx.application.bot_data = {"db": db, "conn": self.conn}
        ctx.user_data = {}
        ctx.bot = MagicMock()
        ctx.bot.send_message = AsyncMock()

        owner_row = {"telegram_id": 99999, "role": ROLE_OWNER, "onboarding_step": None}
        with (
            patch("bot.handlers.messages.user_row", AsyncMock(return_value=owner_row)),
            patch("bot.handlers.messages.PETINGGI_GID", -100777),
        ):
            # 1. Owner types trigger keyword in PM -> trigger replies with HTML
            up_trig = _make_pm_update(99999, "Dhruva Logo")
            await messages.on_private_message(up_trig, ctx)
            up_trig.message.reply_text.assert_awaited_once_with(
                "<b>Hal: Logo Dhruva</b>\nhttps://s.id/dhruva-logo",
                parse_mode="HTML",
            )
            ctx.bot.send_message.assert_not_awaited()

            # 2. Owner types non-trigger text in PM -> still ignored (not forwarded to PETINGGI_GID)
            up_chat = _make_pm_update(99999, "tes biasa")
            await messages.on_private_message(up_chat, ctx)
            up_chat.message.reply_text.assert_not_awaited()
            ctx.bot.send_message.assert_not_awaited()

    async def test_owner_pm_trigger_draft_works_and_isolated_from_group(self) -> None:
        db = MagicMock()
        ctx = MagicMock()
        ctx.application = MagicMock()
        ctx.application.bot_data = {"db": db, "conn": self.conn}
        ctx.user_data = {"trigger_draft": {"keyword": "tes_baru", "messages": [], "chat_id": 99999}}

        owner_row = {"telegram_id": 99999, "role": ROLE_OWNER, "onboarding_step": None}
        with patch("bot.handlers.messages.user_row", AsyncMock(return_value=owner_row)):
            # PM draft captures message
            up_pm = _make_pm_update(99999, "Isi balasan baru", chat_id=99999, chat_type="private")
            await messages.on_private_message(up_pm, ctx)
            self.assertEqual(ctx.user_data["trigger_draft"]["messages"], ["Isi balasan baru"])
            up_pm.message.reply_text.assert_awaited_once()

            # Group message does NOT get captured into PM draft
            up_grp = _make_pm_update(99999, "halo grup", chat_id=-100555, chat_type="supergroup")
            executed = await triggers.check_and_execute_trigger(self.conn, up_grp, ctx, "halo grup")
            self.assertFalse(executed)
            self.assertEqual(ctx.user_data["trigger_draft"]["messages"], ["Isi balasan baru"])

    async def test_trigger_html_fallback_to_plain_text_and_empty_skip(self) -> None:
        self.raw.execute(
            "INSERT INTO triggers (keyword, actions_json, created_by) VALUES (?, ?, ?)",
            ("rumus", json.dumps(["a < b & c > d"]), 99999),
        )
        self.raw.commit()

        ctx = MagicMock()
        ctx.user_data = {}
        up = _make_pm_update(123, "rumus")
        up.message.reply_text = AsyncMock(side_effect=[Exception("Bad HTML"), None])

        executed = await triggers.check_and_execute_trigger(self.conn, up, ctx, "rumus")
        self.assertTrue(executed)
        self.assertEqual(up.message.reply_text.await_count, 2)
        self.assertEqual(up.message.reply_text.await_args_list[0].kwargs["parse_mode"], "HTML")
        self.assertEqual(up.message.reply_text.await_args_list[1].kwargs["parse_mode"], None)

        # Empty text skips DB query
        mock_conn = MagicMock()
        mock_conn.execute = AsyncMock()
        res_empty = await triggers.check_and_execute_trigger(mock_conn, up, ctx, "   ")
        self.assertFalse(res_empty)
        mock_conn.execute.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
