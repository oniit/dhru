from __future__ import annotations

import json
import os
import sqlite3
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

os.environ.setdefault("API_ID", "12345")
os.environ.setdefault("API_HASH", "dummy_hash")

import checker
from bot.database import Database
from bot.handlers import pfp


class _AsyncCursorWrapper:
    def __init__(self, cur: sqlite3.Cursor) -> None:
        self._cur = cur

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    async def fetchall(self):
        return self._cur.fetchall()

    async def fetchone(self):
        return self._cur.fetchone()


class _AsyncSqliteWrapper:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    async def execute(self, sql: str, params=()):
        return _AsyncCursorWrapper(self._conn.execute(sql, params))

    async def commit(self) -> None:
        self._conn.commit()


def _make_memory_userbot_conn() -> _AsyncSqliteWrapper:
    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row
    raw.execute(
        """
        CREATE TABLE userbot_requests (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            chat_id TEXT NOT NULL,
            action TEXT NOT NULL,
            status TEXT DEFAULT 'PENDING',
            result TEXT,
            created_at REAL NOT NULL,
            updated_at REAL NOT NULL
        )
        """
    )
    raw.commit()
    return _AsyncSqliteWrapper(raw)


class TestPfpSparseRange(unittest.IsolatedAsyncioTestCase):
    async def test_checker_scan_range_skips_deleted_gaps_and_service_msgs(self) -> None:
        # Simulate reverse-chronological messages returned by get_chat_history
        # between 120..6363: 6 posts at 6353..6363, gap down to 123, 3 posts at 120..123,
        # 1 service message at 121, and 1 older post at 100 (< start_id)
        msgs = [
            MagicMock(id=6363, service=None),
            MagicMock(id=6360, service=None),
            MagicMock(id=6355, service=None),
            MagicMock(id=6353, service=None),
            MagicMock(id=123, service=None),
            MagicMock(id=122, service=None),
            MagicMock(id=121, service=MagicMock()),  # service msg ignored
            MagicMock(id=120, service=None),
            MagicMock(id=100, service=None),  # stops iteration
            MagicMock(id=99, service=None),
        ]

        async def _fake_history(chat_id, offset_id=0, limit=0):
            assert chat_id == "ch_test"
            assert offset_id == 6364
            for m in msgs:
                yield m

        fake_app = MagicMock()
        fake_app.get_chat_history = _fake_history

        res = await checker._scan_range_ids_with_userbot(fake_app, "ch_test", 120, 6363)
        self.assertFalse(res["exceeded"])
        self.assertEqual(res["ids"], [120, 122, 123, 6353, 6355, 6360, 6363])

    async def test_checker_scan_range_detects_over_100_real_posts(self) -> None:
        async def _fake_history(chat_id, offset_id=0, limit=0):
            for mid in range(2000, 1800, -1):
                yield MagicMock(id=mid, service=None)

        fake_app = MagicMock()
        fake_app.get_chat_history = _fake_history

        res = await checker._scan_range_ids_with_userbot(fake_app, -100123, 1, 2000)
        self.assertTrue(res["exceeded"])
        self.assertEqual(res["ids"], [])

    async def test_checker_process_userbot_requests_scan_and_forward_ids(self) -> None:
        conn = _make_memory_userbot_conn()
        now = time.time()
        await conn.execute(
            "INSERT INTO userbot_requests (chat_id, action, status, created_at, updated_at) VALUES (?, ?, 'PENDING', ?, ?)",
            ("0", "SCAN_RANGE:@ch_src:120:6363", now, now),
        )
        await conn.execute(
            "INSERT INTO userbot_requests (chat_id, action, status, created_at, updated_at) VALUES (?, ?, 'PENDING', ?, ?)",
            ("0", "FORWARD_IDS:@ch_src:120,123,6353", now, now),
        )
        await conn.commit()

        async def _fake_history(chat_id, offset_id=0, limit=0):
            for mid in (6353, 123, 120):
                yield MagicMock(id=mid, service=None)

        fake_app = MagicMock()
        fake_app.get_chat_history = _fake_history
        fake_app.forward_messages = AsyncMock(return_value=[MagicMock(), MagicMock(), MagicMock()])

        with patch.object(checker, "app", fake_app), patch.object(checker, "KEEP_CH_ID", -100999):
            processed = await checker.process_userbot_requests(conn)

        self.assertEqual(processed, 2)
        cur = await conn.execute("SELECT id, status, result FROM userbot_requests ORDER BY id ASC")
        rows = await cur.fetchall()
        self.assertEqual(rows[0]["status"], "DONE")
        self.assertEqual(json.loads(rows[0]["result"]), {"ids": [120, 123, 6353], "exceeded": False})
        self.assertEqual(rows[1]["status"], "DONE")
        self.assertEqual(json.loads(rows[1]["result"]), {"forwarded": 3})

    async def test_pfp_forward_explicit_ids_and_ipc_fallback(self) -> None:
        bot = MagicMock()
        bot.forward_messages = AsyncMock(return_value=[MagicMock(), MagicMock(), MagicMock()])
        count, err = await pfp.forward_posts_to_keep(
            bot, None, None, -100999, "@ch", 120, 6363, message_ids=[120, 123, 6353]
        )
        self.assertEqual(count, 3)
        self.assertIsNone(err)
        bot.forward_messages.assert_awaited_once_with(
            chat_id=-100999,
            from_chat_id="@ch",
            message_ids=[120, 123, 6353],
        )

        # Fallback to FORWARD_IDS when Bot API fails
        db = MagicMock(spec=Database)
        db.create_userbot_request = AsyncMock(return_value=77)
        db.get_userbot_request = AsyncMock(
            return_value={"status": "DONE", "result": json.dumps({"forwarded": 3})}
        )
        conn = MagicMock()
        bot.forward_messages = AsyncMock(side_effect=Exception("Chat not found"))
        with patch("asyncio.sleep", AsyncMock()):
            count2, err2 = await pfp.forward_posts_to_keep(
                bot, conn, db, -100999, "@ch", 120, 6363, message_ids=[120, 123, 6353]
            )
        self.assertEqual(count2, 3)
        self.assertIsNone(err2)
        db.create_userbot_request.assert_awaited_once_with(
            conn, "0", "FORWARD_IDS:@ch:120,123,6353"
        )

    async def test_cmd_pfp_wide_sparse_range_succeeds_and_awards_actual_count(self) -> None:
        db = MagicMock(spec=Database)
        db.get_setting = AsyncMock(return_value="0")
        db.log_pfp_forward = AsyncMock()
        db.add_agra = AsyncMock()
        conn = MagicMock()
        dup_cur = MagicMock()
        dup_cur.fetchone = AsyncMock(return_value=None)
        conn.execute = AsyncMock(return_value=dup_cur)

        status_msg = MagicMock()
        status_msg.edit_text = AsyncMock()
        update = MagicMock()
        update.effective_user.id = 555
        update.effective_chat.id = 555
        update.effective_chat.type = "private"
        update.effective_message.reply_text = AsyncMock(return_value=status_msg)

        context = MagicMock()
        context.args = ["https://t.me/ch_sparse/120", "to", "https://t.me/ch_sparse/6363"]
        context.application.bot_data = {"db": db, "conn": conn}
        context.bot.forward_messages = AsyncMock(return_value=[MagicMock()] * 6)

        sparse_ids = [120, 121, 123, 6353, 6358, 6363]
        with (
            patch("bot.handlers.pfp.KEEP_CH_ID", -100999),
            patch("bot.handlers.pfp.resolve_pfp_credit_user_id", AsyncMock(return_value=(555, False))),
            patch(
                "bot.handlers.pfp._scan_range_via_userbot_ipc",
                AsyncMock(return_value=(sparse_ids, False, None)),
            ),
        ):
            await pfp.cmd_pfp(update, context)

        context.bot.forward_messages.assert_awaited_once_with(
            chat_id=-100999,
            from_chat_id="@ch_sparse",
            message_ids=sparse_ids,
        )
        db.log_pfp_forward.assert_awaited_once()
        log_kw = db.log_pfp_forward.await_args.kwargs
        self.assertEqual(log_kw["first_msg_id"], 120)
        self.assertEqual(log_kw["last_msg_id"], 6363)
        self.assertEqual(log_kw["forwarded_count"], 6)
        db.add_agra.assert_awaited_once()
        self.assertEqual(db.add_agra.await_args.kwargs["amount"], 6)
        final_text = status_msg.edit_text.await_args.args[0]
        self.assertIn("<b>6</b> dari <b>6</b> post", final_text)
        self.assertIn("+6 Agra", final_text)


if __name__ == "__main__":
    unittest.main()
