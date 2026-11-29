from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from telegram import Chat, ChatMember, Update, User
from telegram.error import BadRequest, Forbidden

from bot import settings
from bot.handlers import commands, messages, register


def _make_user(uid: int, username: str = "user", first_name: str = "User") -> MagicMock:
    u = MagicMock(spec=User)
    u.id = uid
    u.username = username
    u.first_name = first_name
    u.full_name = first_name
    u.is_bot = False
    return u


def _make_ctx(db: MagicMock | None = None) -> MagicMock:
    ctx = MagicMock()
    ctx.application = MagicMock()
    ctx.application.bot_data = {
        "db": db or MagicMock(),
        "conn": MagicMock(),
    }
    ctx.bot = MagicMock()
    ctx.bot.send_message = AsyncMock()
    ctx.bot.leave_chat = AsyncMock()
    ctx.bot.get_chat = AsyncMock()
    ctx.bot.export_chat_invite_link = AsyncMock()
    ctx.args = []
    return ctx


def _make_my_chat_member_update(
    chat_id: int,
    chat_type: str,
    title: str,
    inviter: User,
    old_status: str,
    new_status: str,
) -> MagicMock:
    up = MagicMock(spec=Update)
    mcm = MagicMock()
    chat = MagicMock(spec=Chat)
    chat.id = chat_id
    chat.type = chat_type
    chat.title = title

    old_m = MagicMock(spec=ChatMember)
    old_m.status = old_status
    old_m.is_member = old_status in (ChatMember.MEMBER, ChatMember.ADMINISTRATOR)

    new_m = MagicMock(spec=ChatMember)
    new_m.status = new_status
    new_m.is_member = new_status in (ChatMember.MEMBER, ChatMember.ADMINISTRATOR)

    mcm.chat = chat
    mcm.from_user = inviter
    mcm.old_chat_member = old_m
    mcm.new_chat_member = new_m
    up.my_chat_member = mcm
    return up


def _make_cmd_update(uid: int, text: str = "/grup") -> MagicMock:
    up = MagicMock(spec=Update)
    u = _make_user(uid)
    chat = MagicMock(spec=Chat)
    chat.id = uid
    chat.type = "private"
    msg = MagicMock()
    msg.text = text
    msg.chat_id = uid
    msg.from_user = u
    msg.reply_text = AsyncMock()
    up.effective_user = u
    up.effective_chat = chat
    up.message = msg
    return up


def _make_cb_update(uid: int, data: str) -> MagicMock:
    up = MagicMock(spec=Update)
    u = _make_user(uid)
    q = MagicMock()
    q.from_user = u
    q.data = data
    q.answer = AsyncMock()
    q.edit_message_text = AsyncMock()
    up.callback_query = q
    up.effective_user = u
    return up


class TestBotGroupsFeature(unittest.IsolatedAsyncioTestCase):
    async def test_auto_leave_when_non_owner_invites_to_group(self) -> None:
        db = MagicMock()
        db.upsert_bot_chat = AsyncMock()
        ctx = _make_ctx(db)
        inviter = _make_user(2002, username="intruder", first_name="Intruder")
        up = _make_my_chat_member_update(
            -100999, "supergroup", "Grup Asing", inviter, ChatMember.LEFT, ChatMember.MEMBER
        )

        with patch.object(settings, "OWNER_ID", 99999):
            await messages.on_my_chat_member(up, ctx)

        ctx.bot.leave_chat.assert_awaited_once_with(-100999)
        db.upsert_bot_chat.assert_awaited_once_with(
            conn=ctx.application.bot_data["conn"],
            chat_id=-100999,
            chat_type="supergroup",
            title="Grup Asing",
            is_active=False,
        )
        # Group notice + Owner DM
        self.assertEqual(ctx.bot.send_message.await_count, 2)
        owner_call = ctx.bot.send_message.await_args_list[1].kwargs
        self.assertEqual(owner_call["chat_id"], 99999)
        self.assertIn("Grup Asing", owner_call["text"])
        self.assertIn("@intruder", owner_call["text"])

    async def test_stay_when_owner_invites_to_group(self) -> None:
        db = MagicMock()
        db.upsert_bot_chat = AsyncMock()
        ctx = _make_ctx(db)
        owner = _make_user(99999, username="owner", first_name="Owner")
        up = _make_my_chat_member_update(
            -100111, "supergroup", "Grup Resmi", owner, ChatMember.LEFT, ChatMember.MEMBER
        )

        with patch.object(settings, "OWNER_ID", 99999):
            await messages.on_my_chat_member(up, ctx)

        ctx.bot.leave_chat.assert_not_awaited()
        db.upsert_bot_chat.assert_awaited_once_with(
            conn=ctx.application.bot_data["conn"],
            chat_id=-100111,
            chat_type="supergroup",
            title="Grup Resmi",
            is_active=True,
        )

    async def test_stay_when_non_owner_promotes_already_joined_bot(self) -> None:
        db = MagicMock()
        db.upsert_bot_chat = AsyncMock()
        ctx = _make_ctx(db)
        admin = _make_user(2002, username="admin", first_name="Admin")
        up = _make_my_chat_member_update(
            -100111, "supergroup", "Grup Resmi", admin, ChatMember.MEMBER, ChatMember.ADMINISTRATOR
        )

        with patch.object(settings, "OWNER_ID", 99999):
            await messages.on_my_chat_member(up, ctx)

        ctx.bot.leave_chat.assert_not_awaited()
        db.upsert_bot_chat.assert_awaited_once_with(
            conn=ctx.application.bot_data["conn"],
            chat_id=-100111,
            chat_type="supergroup",
            title="Grup Resmi",
            is_active=True,
        )

    async def test_ignore_channel_when_non_owner_adds_bot(self) -> None:
        db = MagicMock()
        db.upsert_bot_chat = AsyncMock()
        ctx = _make_ctx(db)
        admin = _make_user(2002)
        up = _make_my_chat_member_update(
            -100222, "channel", "Channel Info", admin, ChatMember.LEFT, ChatMember.ADMINISTRATOR
        )

        with patch.object(settings, "OWNER_ID", 99999):
            await messages.on_my_chat_member(up, ctx)

        ctx.bot.leave_chat.assert_not_awaited()
        db.upsert_bot_chat.assert_awaited_once_with(
            conn=ctx.application.bot_data["conn"],
            chat_id=-100222,
            chat_type="channel",
            title="Channel Info",
            is_active=True,
        )

    async def test_cmd_bot_groups_owner_only(self) -> None:
        db = MagicMock()
        ctx = _make_ctx(db)
        up = _make_cmd_update(2002, "/grup")

        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cmd_bot_groups(up, ctx)

        up.message.reply_text.assert_awaited_once()
        self.assertIn("khusus Owner", up.message.reply_text.await_args.args[0])

    async def test_cmd_bot_groups_lists_groups_links_and_cleans_gone_groups(self) -> None:
        db = MagicMock()
        db.list_active_bot_chats = AsyncMock(
            return_value=[
                (-1001, "Grup A"),
                (-1002, "Grup B"),
                (-1003, "Grup C"),
                (-1004, "Grup D"),
                (-1005, "Grup E"),
            ]
        )
        db.upsert_bot_chat = AsyncMock()
        ctx = _make_ctx(db)

        async def _fake_get_chat(cid: int):
            if cid == -1001:
                return MagicMock(title="Grup A", type="supergroup", username="grup_a", invite_link=None)
            if cid == -1002:
                return MagicMock(title="Grup B", type="supergroup", username=None, invite_link="https://t.me/+InviteB")
            if cid == -1003:
                return MagicMock(title="Grup C", type="group", username=None, invite_link=None)
            if cid == -1004:
                return MagicMock(title="Grup D", type="supergroup", username=None, invite_link=None)
            raise Forbidden("Forbidden: bot was kicked from the supergroup chat")

        async def _fake_export(cid: int):
            if cid == -1003:
                return "https://t.me/+ExportC"
            raise Forbidden("Not enough rights")

        ctx.bot.get_chat = AsyncMock(side_effect=_fake_get_chat)
        ctx.bot.export_chat_invite_link = AsyncMock(side_effect=_fake_export)

        up = _make_cmd_update(99999, "/grup")
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cmd_bot_groups(up, ctx)

        up.message.reply_text.assert_awaited_once()
        text = up.message.reply_text.await_args.args[0]
        kwargs = up.message.reply_text.await_args.kwargs
        self.assertTrue(kwargs["disable_web_page_preview"])
        self.assertIn("https://t.me/grup_a", text)
        self.assertIn("https://t.me/+InviteB", text)
        self.assertIn("https://t.me/+ExportC", text)
        self.assertIn("bot bukan admin", text)
        self.assertIn("dinonaktifkan dari daftar", text)

        # Group E was auto-deactivated in DB
        db.upsert_bot_chat.assert_awaited_once_with(
            conn=ctx.application.bot_data["conn"],
            chat_id=-1005,
            chat_type="supergroup",
            title="Grup E",
            is_active=False,
        )

        # Inline buttons exist only for A, B, C, D + Refresh button
        markup = kwargs["reply_markup"]
        callbacks = [btn.callback_data for row in markup.inline_keyboard for btn in row]
        self.assertIn("botgrp:ask:-1001:0", callbacks)
        self.assertIn("botgrp:ask:-1004:0", callbacks)
        self.assertNotIn("botgrp:ask:-1005:0", callbacks)
        self.assertIn("botgrp:page:0", callbacks)

    async def test_cmd_bot_groups_pagination(self) -> None:
        db = MagicMock()
        db.list_active_bot_chats = AsyncMock(
            return_value=[(-1000 - i, f"Grup {i:02d}") for i in range(10)]
        )
        db.upsert_bot_chat = AsyncMock()
        ctx = _make_ctx(db)
        ctx.bot.get_chat = AsyncMock(
            side_effect=lambda cid: MagicMock(
                title=f"Grup {abs(cid) - 1000:02d}",
                type="supergroup",
                username=f"g{abs(cid)}",
                invite_link=None,
            )
        )

        up = _make_cmd_update(99999, "/grup")
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cmd_bot_groups(up, ctx)

        text_p0 = up.message.reply_text.await_args.args[0]
        self.assertIn("Hal 1/2", text_p0)
        callbacks_p0 = [
            btn.callback_data
            for row in up.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
            for btn in row
        ]
        self.assertIn("botgrp:page:1", callbacks_p0)

        cb_up = _make_cb_update(99999, "botgrp:page:1")
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cb_bot_groups(cb_up, ctx)

        text_p1 = cb_up.callback_query.edit_message_text.await_args.args[0]
        self.assertIn("Hal 2/2", text_p1)

    async def test_callback_security_and_kick_flow(self) -> None:
        db = MagicMock()
        db.get_bot_chat = AsyncMock(return_value={"chat_id": -100777, "type": "supergroup", "title": "Grup Target"})
        db.upsert_bot_chat = AsyncMock()
        ctx = _make_ctx(db)

        # Non-owner blocked
        cb_non = _make_cb_update(3001, "botgrp:kick:-100777:0")
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cb_bot_groups(cb_non, ctx)
        cb_non.callback_query.answer.assert_awaited_once_with("⛔ Khusus Owner.", show_alert=True)
        ctx.bot.leave_chat.assert_not_awaited()

        # Owner ask confirmation
        cb_ask = _make_cb_update(99999, "botgrp:ask:-100777:0")
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cb_bot_groups(cb_ask, ctx)
        ask_markup = cb_ask.callback_query.edit_message_text.await_args.kwargs["reply_markup"]
        ask_cbs = [btn.callback_data for row in ask_markup.inline_keyboard for btn in row]
        self.assertIn("botgrp:kick:-100777:0", ask_cbs)
        self.assertIn("botgrp:page:0", ask_cbs)

        # Owner confirm kick
        cb_kick = _make_cb_update(99999, "botgrp:kick:-100777:0")
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cb_bot_groups(cb_kick, ctx)
        ctx.bot.leave_chat.assert_awaited_once_with(-100777)
        db.upsert_bot_chat.assert_awaited_once_with(
            conn=ctx.application.bot_data["conn"],
            chat_id=-100777,
            chat_type="supergroup",
            title="Grup Target",
            is_active=False,
        )
        self.assertIn("berhasil keluar", cb_kick.callback_query.edit_message_text.await_args.args[0])

    async def test_cmd_kick_bot_validation_and_execution(self) -> None:
        db = MagicMock()
        db.get_bot_chat = AsyncMock(return_value={"chat_id": -100888, "type": "supergroup", "title": "Grup Uji"})
        db.upsert_bot_chat = AsyncMock()
        ctx = _make_ctx(db)

        # Non-owner blocked
        up_non = _make_cmd_update(2002, "/kickbot -100888")
        ctx.args = ["-100888"]
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cmd_kick_bot(up_non, ctx)
        self.assertIn("khusus Owner", up_non.message.reply_text.await_args.args[0])
        ctx.bot.leave_chat.assert_not_awaited()

        # Positive ID rejected
        up_pos = _make_cmd_update(99999, "/kickbot 12345")
        ctx.args = ["12345"]
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cmd_kick_bot(up_pos, ctx)
        self.assertIn("negatif", up_pos.message.reply_text.await_args.args[0])
        ctx.bot.leave_chat.assert_not_awaited()

        # Channel rejected
        db.get_bot_chat = AsyncMock(return_value={"chat_id": -100888, "type": "channel", "title": "Channel"})
        up_ch = _make_cmd_update(99999, "/kickbot -100888")
        ctx.args = ["-100888"]
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cmd_kick_bot(up_ch, ctx)
        self.assertIn("bukan grup", up_ch.message.reply_text.await_args.args[0])
        ctx.bot.leave_chat.assert_not_awaited()

        # Valid group executed
        db.get_bot_chat = AsyncMock(return_value={"chat_id": -100888, "type": "supergroup", "title": "Grup Uji"})
        up_ok = _make_cmd_update(99999, "/kickbot -100888")
        ctx.args = ["-100888"]
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cmd_kick_bot(up_ok, ctx)
        ctx.bot.leave_chat.assert_awaited_once_with(-100888)
        db.upsert_bot_chat.assert_awaited_once()
        self.assertIn("berhasil keluar", up_ok.message.reply_text.await_args.args[0])

    def test_handlers_registered(self) -> None:
        app = MagicMock()
        app.bot_data = {}
        added = []
        app.add_handler = lambda h, **kw: added.append(h)

        register.register_all(app, MagicMock())
        cmd_names = set()
        cb_patterns = set()
        for h in added:
            if hasattr(h, "commands"):
                cmd_names.update(h.commands)
            if hasattr(h, "pattern") and h.pattern is not None:
                cb_patterns.add(h.pattern.pattern)

        self.assertTrue({"grup", "groups", "listgrup", "kickbot", "leavegrup", "keluargrup"}.issubset(cmd_names))
        self.assertIn("^botgrp:", cb_patterns)

    async def test_deactivated_and_migrated_group_auto_deactivated(self) -> None:
        db = MagicMock()
        db.get_bot_chat = AsyncMock(
            return_value={"chat_id": -5338302830, "type": "group", "title": "Grup Lama"}
        )
        db.upsert_bot_chat = AsyncMock()
        ctx = _make_ctx(db)

        # 1. leave_chat raises BadRequest("Chat is deactivated") -> cleaned up as inactive
        ctx.bot.leave_chat = AsyncMock(side_effect=BadRequest("Chat is deactivated"))
        ok, msg = await commands._kick_bot_from_group(ctx.bot, db, ctx.application.bot_data["conn"], -5338302830)
        self.assertTrue(ok)
        self.assertIn("Status diperbarui menjadi nonaktif", msg)
        db.upsert_bot_chat.assert_awaited_once_with(
            conn=ctx.application.bot_data["conn"],
            chat_id=-5338302830,
            chat_type="group",
            title="Grup Lama",
            is_active=False,
        )

        # 2. get_chat returns migrated basic group -> auto-deactivated in /grup listing
        db.upsert_bot_chat.reset_mock()
        ctx.bot.get_chat = AsyncMock(
            return_value=MagicMock(
                title="Grup Lama",
                type="group",
                username=None,
                invite_link=None,
                migrate_to_chat_id=-100999888,
            )
        )
        info = await commands._fetch_group_info_and_link(
            ctx.bot, db, ctx.application.bot_data["conn"], -5338302830, "Grup Lama"
        )
        self.assertFalse(info["still_active"])
        self.assertIn("migrasi", info["link_note"])
        db.upsert_bot_chat.assert_awaited_once_with(
            conn=ctx.application.bot_data["conn"],
            chat_id=-5338302830,
            chat_type="group",
            title="Grup Lama",
            is_active=False,
        )

    async def test_cmd_bot_groups_name_filter_and_clear(self) -> None:
        db = MagicMock()
        groups_list = [(-1001, "Grup Umum")] + [
            (-2000 - i, f"Praveśa Kelompok {i:02d}") for i in range(10)
        ]
        db.list_active_bot_chats = AsyncMock(return_value=groups_list)
        db.upsert_bot_chat = AsyncMock()
        ctx = _make_ctx(db)
        ctx.bot.get_chat = AsyncMock(
            side_effect=lambda cid: MagicMock(
                title=dict(groups_list)[cid],
                type="supergroup",
                username=f"g{abs(cid)}",
                invite_link=None,
            )
        )

        # 1. /grup pravesa matches 10 diacritic groups, skips "Grup Umum"
        up = _make_cmd_update(99999, "/grup pravesa")
        sent_msg = MagicMock()
        sent_msg.chat_id = 99999
        sent_msg.message_id = 555
        up.message.reply_text = AsyncMock(return_value=sent_msg)
        ctx.args = ["pravesa"]
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cmd_bot_groups(up, ctx)

        text_p0 = up.message.reply_text.await_args.args[0]
        self.assertIn("Filter: <code>pravesa</code>", text_p0)
        self.assertIn("Cocok: 10 | Hal 1/2", text_p0)
        self.assertNotIn("Grup Umum", text_p0)
        # Only 8 get_chat calls for page 0
        self.assertEqual(ctx.bot.get_chat.await_count, 8)
        callbacks_p0 = [
            btn.callback_data
            for row in up.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard
            for btn in row
        ]
        self.assertIn("botgrp:all", callbacks_p0)
        self.assertIn("botgrp:page:1", callbacks_p0)

        # 2. Pagination preserves filter for that specific message
        cb_page1 = _make_cb_update(99999, "botgrp:page:1")
        cb_page1.callback_query.message = MagicMock(chat_id=99999, message_id=555)
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cb_bot_groups(cb_page1, ctx)
        text_p1 = cb_page1.callback_query.edit_message_text.await_args.args[0]
        self.assertIn("Filter: <code>pravesa</code>", text_p1)
        self.assertIn("Hal 2/2", text_p1)
        self.assertNotIn("Grup Umum", text_p1)

        # 3. Clicking "Semua Grup" (botgrp:all) clears filter and shows all 11 groups
        cb_all = _make_cb_update(99999, "botgrp:all")
        cb_all.callback_query.message = MagicMock(chat_id=99999, message_id=555)
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cb_bot_groups(cb_all, ctx)
        text_all = cb_all.callback_query.edit_message_text.await_args.args[0]
        self.assertIn("Total: 11", text_all)
        self.assertIn("Grup Umum", text_all)

        # 4. Non-matching filter shows helpful empty state + button
        up_empty = _make_cmd_update(99999, "/grup tidakada123")
        up_empty.message.reply_text = AsyncMock(return_value=MagicMock(chat_id=99999, message_id=556))
        ctx.args = ["tidakada123"]
        with patch.object(settings, "OWNER_ID", 99999):
            await commands.cmd_bot_groups(up_empty, ctx)
        empty_text = up_empty.message.reply_text.await_args.args[0]
        self.assertIn("Tidak ditemukan grup aktif", empty_text)


if __name__ == "__main__":
    unittest.main()
