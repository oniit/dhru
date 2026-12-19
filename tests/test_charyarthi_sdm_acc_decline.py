from __future__ import annotations

import json
import sqlite3
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import CallbackQuery, Chat, Message, Update, User

from bot.database import (
    ROLE_ADMIN,
    ROLE_CHARYARTHI,
    ROLE_INTERNAL,
    ROLE_PUBLIC,
    ROLE_PURNA,
    ROLE_STUDENT,
    SCHEMA,
    Database,
)
from bot.handlers import commands
from bot.handlers.common import profile_from_row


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

    async def executescript(self, script: str) -> None:
        self._raw.executescript(script)

    async def commit(self) -> None:
        self._raw.commit()

    async def close(self) -> None:
        self._raw.close()


def _make_memory_db():
    raw = sqlite3.connect(":memory:")
    raw.row_factory = sqlite3.Row
    raw.executescript(SCHEMA)
    return Database(), _AsyncConn(raw), raw


def _seed_user(raw: sqlite3.Connection, uid: int, role: str, profile: dict, first_name: str = "User", username: str = "user") -> None:
    raw.execute(
        """
        INSERT INTO users (telegram_id, username, first_name, role, profile_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, 1000.0, 1000.0)
        """,
        (uid, username, first_name, role, json.dumps(profile)),
    )
    raw.commit()


def _make_ctx(db: Database, conn: _AsyncConn) -> MagicMock:
    ctx = MagicMock()
    ctx.bot = MagicMock()
    ctx.bot.send_message = AsyncMock()
    ctx.application = MagicMock()
    ctx.application.bot_data = {"db": db, "conn": conn}
    return ctx


class TestCharyarthiSdmAccDecline(unittest.IsolatedAsyncioTestCase):
    async def test_can_decide_charyarthi_matrix(self) -> None:
        db, conn, raw = _make_memory_db()
        try:
            _seed_user(raw, 101, ROLE_INTERNAL, {"position_detail": ["d_hrd"]}, "SDM Satu", "sdm1")
            _seed_user(raw, 102, ROLE_INTERNAL, {"position_detail": ["d_umum_sdm"]}, "SDM Legacy", "sdm_leg")
            _seed_user(raw, 103, ROLE_INTERNAL, {"position_detail": ["d_editor"]}, "Editor", "editor1")
            _seed_user(raw, 104, ROLE_PURNA, {"position_detail": ["d_hrd"]}, "Purna SDM", "purna_sdm")
            _seed_user(raw, 105, ROLE_STUDENT, {"position_detail": ["d_hrd"]}, "Mhs", "mhs1")
            _seed_user(raw, 106, ROLE_PUBLIC, {}, "Publik", "pub1")
            _seed_user(raw, 107, ROLE_ADMIN, {"position_detail": ["d_hrd"]}, "Admin SDM", "adm_sdm")

            with patch("bot.handlers.commands.is_admin_elevated", side_effect=lambda uid: uid == 999):
                self.assertTrue(await commands._can_decide_charyarthi(conn, db, 999))
                self.assertTrue(await commands._can_decide_charyarthi(conn, db, 101))
                self.assertTrue(await commands._can_decide_charyarthi(conn, db, 102))
                self.assertTrue(await commands._can_decide_charyarthi(conn, db, 107))
                self.assertFalse(await commands._can_decide_charyarthi(conn, db, 103))
                self.assertFalse(await commands._can_decide_charyarthi(conn, db, 104))
                self.assertFalse(await commands._can_decide_charyarthi(conn, db, 105))
                self.assertFalse(await commands._can_decide_charyarthi(conn, db, 106))
                self.assertFalse(await commands._can_decide_charyarthi(conn, db, 888888))
        finally:
            await conn.close()

    async def test_sdm_can_acc_and_rej_via_channel_callbacks(self) -> None:
        db, conn, raw = _make_memory_db()
        try:
            sdm_uid = 201
            cand_uid = 301
            _seed_user(raw, sdm_uid, ROLE_INTERNAL, {"position_detail": ["d_hrd"]}, "Staf SDM", "staf_sdm")
            _seed_user(
                raw,
                cand_uid,
                ROLE_CHARYARTHI,
                {
                    "full_name": "Pelamar Satu",
                    "target_division_1": "d_editor",
                    "target_division_2": "d_mpps",
                    "application_status": "PENDING",
                },
                "Pelamar",
                "pelamar1",
            )

            ctx = _make_ctx(db, conn)
            sdm_user = MagicMock(spec=User)
            sdm_user.id = sdm_uid
            sdm_user.username = "staf_sdm"
            sdm_user.first_name = "Staf SDM"

            q_acc = MagicMock(spec=CallbackQuery)
            q_acc.data = f"charyarthi:acc:{cand_uid}:1"
            q_acc.from_user = sdm_user
            q_acc.message = MagicMock(spec=Message)
            q_acc.message.chat_id = -100999
            q_acc.message.text = "Pendaftar"
            q_acc.message.text_html = "<b>Pendaftar</b>"
            q_acc.answer = AsyncMock()
            q_acc.edit_message_text = AsyncMock()
            q_acc.edit_message_reply_markup = AsyncMock()

            up_acc = MagicMock(spec=Update)
            up_acc.callback_query = q_acc

            with patch("bot.handlers.commands.is_admin_elevated", return_value=False), \
                 patch("bot.handlers.commands.SDM_GROUP_ID", -100555666):
                await commands.on_callback(up_acc, ctx)

            row_acc = await db.get_user(conn, cand_uid)
            self.assertEqual(row_acc["role"], ROLE_INTERNAL)
            prof_acc = profile_from_row(row_acc)
            self.assertEqual(prof_acc["application_status"], "ACCEPTED")
            self.assertIn("d_editor", prof_acc["position_detail"])
            q_acc.answer.assert_called_with("Pelamar berhasil diterima sebagai Charya!")
            self.assertIn("Staf SDM", q_acc.edit_message_text.await_args.args[0])

            sdm_acc_calls = [c for c in ctx.bot.send_message.call_args_list if c.kwargs.get("chat_id") == -100555666]
            self.assertEqual(len(sdm_acc_calls), 1)
            sdm_acc_txt = sdm_acc_calls[0].kwargs["text"]
            self.assertIn("Chāryārthī Diterima", sdm_acc_txt)
            self.assertIn("Pelamar Satu", sdm_acc_txt)
            self.assertIn("@pelamar1", sdm_acc_txt)
            self.assertIn("Editorial &amp; Konten", sdm_acc_txt)
            self.assertIn("Staf SDM", sdm_acc_txt)

            # Reset to CHARYARTHI PENDING and test REJ by SDM
            ctx.bot.send_message.reset_mock()
            await db.set_role(conn, cand_uid, ROLE_CHARYARTHI)
            await db.set_profile_partial(conn, cand_uid, {"application_status": "PENDING"})

            q_rej = MagicMock(spec=CallbackQuery)
            q_rej.data = f"charyarthi:rej:{cand_uid}"
            q_rej.from_user = sdm_user
            q_rej.message = MagicMock(spec=Message)
            q_rej.message.chat_id = -100999
            q_rej.message.text = "Pendaftar"
            q_rej.message.text_html = "<b>Pendaftar</b>"
            q_rej.answer = AsyncMock()
            q_rej.edit_message_text = AsyncMock()
            q_rej.edit_message_reply_markup = AsyncMock()

            up_rej = MagicMock(spec=Update)
            up_rej.callback_query = q_rej

            with patch("bot.handlers.commands.is_admin_elevated", return_value=False), \
                 patch("bot.handlers.commands.SDM_GROUP_ID", -100555666):
                await commands.on_callback(up_rej, ctx)

            row_rej = await db.get_user(conn, cand_uid)
            self.assertEqual(row_rej["role"], ROLE_PUBLIC)
            prof_rej = profile_from_row(row_rej)
            self.assertEqual(prof_rej["application_status"], "REJECTED")
            q_rej.answer.assert_called_with("Lamaran telah ditolak dan di-rollback ke publik.")
            self.assertIn("Staf SDM", q_rej.edit_message_text.await_args.args[0])

            sdm_rej_calls = [c for c in ctx.bot.send_message.call_args_list if c.kwargs.get("chat_id") == -100555666]
            self.assertEqual(len(sdm_rej_calls), 1)
            sdm_rej_txt = sdm_rej_calls[0].kwargs["text"]
            self.assertIn("Chāryārthī Ditolak", sdm_rej_txt)
            self.assertIn("Pelamar Satu", sdm_rej_txt)
            self.assertIn("@pelamar1", sdm_rej_txt)
            self.assertIn("Staf SDM", sdm_rej_txt)
        finally:
            await conn.close()

    async def test_non_sdm_internal_blocked_and_other_settings_unchanged(self) -> None:
        db, conn, raw = _make_memory_db()
        try:
            sdm_uid = 201
            editor_uid = 202
            cand_uid = 302
            _seed_user(raw, sdm_uid, ROLE_INTERNAL, {"position_detail": ["d_hrd"]}, "Staf SDM", "staf_sdm")
            _seed_user(raw, editor_uid, ROLE_INTERNAL, {"position_detail": ["d_editor"]}, "Staf Editor", "staf_ed")
            _seed_user(
                raw,
                cand_uid,
                ROLE_CHARYARTHI,
                {
                    "full_name": "Pelamar Dua",
                    "target_division_1": "d_mpps",
                    "application_status": "PENDING",
                },
                "Pelamar2",
                "pelamar2",
            )

            ctx = _make_ctx(db, conn)
            ed_user = MagicMock(spec=User)
            ed_user.id = editor_uid
            ed_user.username = "staf_ed"
            ed_user.first_name = "Staf Editor"

            for cb_data in (f"charyarthi:acc:{cand_uid}:1", f"charyarthi:rej:{cand_uid}"):
                q = MagicMock(spec=CallbackQuery)
                q.data = cb_data
                q.from_user = ed_user
                q.message = MagicMock(spec=Message)
                q.message.chat_id = -100999
                q.answer = AsyncMock()
                up = MagicMock(spec=Update)
                up.callback_query = q
                with patch("bot.handlers.commands.is_admin_elevated", return_value=False):
                    await commands.on_callback(up, ctx)
                q.answer.assert_called_with("Hanya Owner, Admin, atau Tim SDM yang berhak memutuskan.", show_alert=True)

            row_after = await db.get_user(conn, cand_uid)
            self.assertEqual(row_after["role"], ROLE_CHARYARTHI)

            # Akses lain tidak berubah: SDM non-elevated tetap tidak bisa ubah /setting_charyarthi via setcharyarthi:
            sdm_user = MagicMock(spec=User)
            sdm_user.id = sdm_uid
            q_set = MagicMock(spec=CallbackQuery)
            q_set.data = "setcharyarthi:master:0"
            q_set.from_user = sdm_user
            q_set.message = MagicMock(spec=Message)
            q_set.message.chat_id = sdm_uid
            q_set.answer = AsyncMock()
            up_set = MagicMock(spec=Update)
            up_set.callback_query = q_set
            with patch("bot.handlers.commands.is_admin_elevated", return_value=False), \
                 patch("bot.handlers.commands.PETINGGI_GID", -100777):
                await commands.on_callback(up_set, ctx)
            q_set.answer.assert_called_with("Hanya admin atau owner yang berhak mengubah pengaturan.", show_alert=True)
        finally:
            await conn.close()

    async def test_sdm_can_use_acc_and_reject_commands_while_editor_cannot(self) -> None:
        db, conn, raw = _make_memory_db()
        try:
            sdm_uid = 201
            editor_uid = 202
            cand_uid = 303
            _seed_user(raw, sdm_uid, ROLE_INTERNAL, {"position_detail": ["d_hrd"]}, "Staf SDM", "staf_sdm")
            _seed_user(raw, editor_uid, ROLE_INTERNAL, {"position_detail": ["d_editor"]}, "Staf Editor", "staf_ed")
            _seed_user(
                raw,
                cand_uid,
                ROLE_CHARYARTHI,
                {
                    "full_name": "Pelamar Tiga",
                    "target_division_1": "d_sarpras",
                    "application_status": "PENDING",
                },
                "Pelamar3",
                "pelamar3",
            )

            ctx = _make_ctx(db, conn)

            def _make_cmd_update(uid: int, text: str) -> MagicMock:
                u = MagicMock(spec=User)
                u.id = uid
                chat = MagicMock(spec=Chat)
                chat.id = uid
                msg = MagicMock(spec=Message)
                msg.text = text
                msg.reply_text = AsyncMock()
                up = MagicMock(spec=Update)
                up.effective_user = u
                up.message = msg
                return up

            # Editor ditolak
            up_ed = _make_cmd_update(editor_uid, f"/acc_charyarthi {cand_uid} 1")
            with patch("bot.handlers.commands.is_admin_elevated", return_value=False):
                await commands.cmd_acc_charyarthi(up_ed, ctx)
            self.assertIn("Owner, Admin, atau Tim SDM", up_ed.message.reply_text.await_args.args[0])

            # SDM berhasil ACC (via command -> tidak kirim notif ke SDM_GROUP_ID)
            up_sdm_acc = _make_cmd_update(sdm_uid, f"/acc_charyarthi {cand_uid} 1")
            with patch("bot.handlers.commands.is_admin_elevated", return_value=False), \
                 patch("bot.handlers.commands.SDM_GROUP_ID", -100555666):
                await commands.cmd_acc_charyarthi(up_sdm_acc, ctx)
            self.assertEqual((await db.get_user(conn, cand_uid))["role"], ROLE_INTERNAL)
            self.assertFalse(any(c.kwargs.get("chat_id") == -100555666 for c in ctx.bot.send_message.call_args_list))

            # Reset ke CHARYARTHI dan SDM berhasil reject (via command -> tidak kirim notif ke SDM_GROUP_ID)
            ctx.bot.send_message.reset_mock()
            await db.set_role(conn, cand_uid, ROLE_CHARYARTHI)
            up_sdm_rej = _make_cmd_update(sdm_uid, f"/reject_charyarthi {cand_uid}")
            with patch("bot.handlers.commands.is_admin_elevated", return_value=False), \
                 patch("bot.handlers.commands.SDM_GROUP_ID", -100555666):
                await commands.cmd_reject_charyarthi(up_sdm_rej, ctx)
            self.assertEqual((await db.get_user(conn, cand_uid))["role"], ROLE_PUBLIC)
            self.assertFalse(any(c.kwargs.get("chat_id") == -100555666 for c in ctx.bot.send_message.call_args_list))
        finally:
            await conn.close()
