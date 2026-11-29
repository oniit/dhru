import asyncio
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import CallbackQuery, Chat, Message, Update, User
from telegram.ext import Application, ConversationHandler

from bot.database import Database, SCHEMA
from bot.handlers import attendance, commands, manosraya, messages, pfp, promo, tugas


class _SyncRowAdapter:
    def __init__(self, row):
        self._row = row

    def keys(self):
        return self._row.keys()

    def __getitem__(self, key):
        return self._row[key]

    def get(self, key, default=None):
        try:
            v = self._row[key]
            return default if v is None else v
        except Exception:
            return default


class _SyncCursorAdapter:
    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = cur.lastrowid
        self.rowcount = cur.rowcount

    async def fetchone(self):
        r = self._cur.fetchone()
        return _SyncRowAdapter(r) if r is not None else None

    async def fetchall(self):
        return [_SyncRowAdapter(r) for r in self._cur.fetchall()]


class _SyncConnAdapter:
    def __init__(self):
        self._raw = sqlite3.connect(":memory:")
        self._raw.row_factory = sqlite3.Row
        self._raw.executescript(SCHEMA)

    async def execute(self, sql, params=()):
        return _SyncCursorAdapter(self._raw.execute(sql, params))

    async def executemany(self, sql, seq):
        self._raw.executemany(sql, seq)

    async def executescript(self, script):
        self._raw.executescript(script)

    async def commit(self):
        self._raw.commit()

    async def close(self):
        self._raw.close()


def _make_user(uid: int, *, first_name: str = "Aria", username: str = "aria"):
    u = MagicMock(spec=User)
    u.id = uid
    u.first_name = first_name
    u.last_name = ""
    u.username = username
    u.language_code = "id"
    u.is_premium = False
    u.is_bot = False
    return u


def _make_ctx(db: Database, conn: _SyncConnAdapter, *, args=None, user_data=None):
    ctx = MagicMock()
    ctx.args = args or []
    ctx.user_data = user_data if user_data is not None else {}
    ctx.bot_data = {"db": db, "conn": conn}
    ctx.application = MagicMock()
    ctx.application.bot_data = {"db": db, "conn": conn}
    ctx.bot = MagicMock()
    ctx.bot.send_message = AsyncMock(return_value=MagicMock(message_id=777))
    ctx.bot.edit_message_text = AsyncMock()
    return ctx


@pytest.mark.asyncio
async def test_manosraya_fallbacks_async_and_double_click_guard():
    db = Database()
    conn = _SyncConnAdapter()
    try:
        uid = 50001
        await db.upsert_user_from_telegram(
            conn,
            telegram_id=uid,
            username="manos_u",
            first_name="Manos",
            last_name="",
            language_code="id",
            is_premium=False,
            is_bot=False,
            raw_profile={},
        )
        user = _make_user(uid, first_name="Manos", username="manos_u")
        up_cmd = MagicMock(spec=Update)
        up_cmd.effective_user = user
        up_cmd.effective_chat = MagicMock(spec=Chat, id=uid, type="private")
        msg_cmd = MagicMock(spec=Message, text="/cancel", chat_id=uid)
        up_cmd.message = msg_cmd
        up_cmd.effective_message = msg_cmd
        up_cmd.callback_query = None

        ctx_fb = _make_ctx(db, conn, user_data={"manos_message": "Aspirasi penting"})
        for fb in manosraya.cmd_manosraya_router.fallbacks:
            res = await fb.callback(up_cmd, ctx_fb)
            assert res == ConversationHandler.END
        assert "manos_message" not in ctx_fb.user_data

        # Double-click race guard on manos:yes
        q1 = MagicMock(spec=CallbackQuery)
        q1.from_user = user
        q1.data = "manos:yes"
        q1.answer = AsyncMock()
        q1.edit_message_reply_markup = AsyncMock()
        q1.message = MagicMock(spec=Message)
        q1.message.edit_text = AsyncMock()

        q2 = MagicMock(spec=CallbackQuery)
        q2.from_user = user
        q2.data = "manos:yes"
        q2.answer = AsyncMock()
        q2.edit_message_reply_markup = AsyncMock()
        q2.message = MagicMock(spec=Message)
        q2.message.edit_text = AsyncMock()

        up1 = MagicMock(spec=Update, effective_user=user, callback_query=q1)
        up2 = MagicMock(spec=Update, effective_user=user, callback_query=q2)
        ctx = _make_ctx(db, conn, user_data={"manos_message": "Satu pesan saja <tag>"})

        async def slow_send(**kwargs):
            await asyncio.sleep(0.02)
            return MagicMock(message_id=888)

        ctx.bot.send_message = AsyncMock(side_effect=slow_send)

        with patch.object(manosraya, "MANOS_CH_ID", -100999888777):
            r1, r2 = await asyncio.gather(
                manosraya.on_confirm_callback(up1, ctx),
                manosraya.on_confirm_callback(up2, ctx),
            )
        assert r1 == ConversationHandler.END
        assert r2 == ConversationHandler.END
        assert ctx.bot.send_message.await_count == 1
        sent_text = ctx.bot.send_message.await_args.kwargs["text"]
        assert "&lt;tag&gt;" in sent_text
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_promo_cancel_callback_pattern_and_step_cleanup():
    app = Application.builder().token("123:TEST").build()
    promo.setup_promo_handlers(app)
    cb_handlers = [h for h in app.handlers.get(0, []) if getattr(h, "callback", None) == promo.promo_callback]
    assert len(cb_handlers) == 1
    pat = cb_handlers[0].pattern
    assert pat.search("promo_set_lpm") is not None
    assert pat.search("promo_set_story") is not None
    assert pat.search("promo_cancel") is not None

    db = Database()
    conn = _SyncConnAdapter()
    try:
        owner_uid = 777001
        await db.upsert_user_from_telegram(
            conn,
            telegram_id=owner_uid,
            username="owner",
            first_name="Owner",
            last_name="",
            language_code="id",
            is_premium=False,
            is_bot=False,
            raw_profile={},
        )
        await db.set_onboarding_step(conn, owner_uid, "PROMO_WAIT_LPM")
        user = _make_user(owner_uid, first_name="Owner", username="owner")
        q = MagicMock(spec=CallbackQuery)
        q.from_user = user
        q.data = "promo_cancel"
        q.answer = AsyncMock()
        q.edit_message_text = AsyncMock()
        up = MagicMock(spec=Update, effective_user=user, callback_query=q)
        ctx = _make_ctx(db, conn)

        with patch("bot.settings.OWNER_ID", owner_uid):
            await promo.promo_callback(up, ctx)

        row = await db.get_user(conn, owner_uid)
        assert row["onboarding_step"] is None
        q.edit_message_text.assert_awaited_once_with("Pengaturan dibatalkan.")
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_html_escaping_and_pfp_label_and_bot_settings_cleanup():
    db = Database()
    conn = _SyncConnAdapter()
    try:
        owner_uid = 888001
        xss_uid = 888002
        await db.upsert_user_from_telegram(
            conn,
            telegram_id=owner_uid,
            username="own",
            first_name="Owner <Top>",
            last_name="",
            language_code="id",
            is_premium=False,
            is_bot=False,
            raw_profile={"full_name": "Owner <Top>"},
        )
        await db.set_role(conn, owner_uid, "owner")
        await db.upsert_user_from_telegram(
            conn,
            telegram_id=xss_uid,
            username="xss_u",
            first_name="<script>alert(1)</script> & Co",
            last_name="",
            language_code="id",
            is_premium=False,
            is_bot=False,
            raw_profile={"full_name": "<script>alert(1)</script> & Co"},
        )
        await db.add_agra(
            conn,
            target_id=xss_uid,
            actor_id=owner_uid,
            amount=50,
            description="test",
            chat_id=None,
            message_id=None,
        )
        await conn.execute("INSERT INTO access_codes (code, created_at, target_role) VALUES (?, ?, ?)", ("CODEXSS1", 100.0, "maba"))
        await conn.execute("INSERT OR REPLACE INTO bot_settings (setting_key, setting_value) VALUES ('charyarthi_div_d_pr', '1')")
        await conn.commit()

        # 1. messages.handle_input_code escapes user name in owner/backup notifications
        ctx = _make_ctx(db, conn)
        xss_user = _make_user(xss_uid, first_name="<script>alert(1)</script> & Co", username="xss_u")
        msg = MagicMock(spec=Message, text="CODEXSS1", chat_id=xss_uid)
        msg.reply_text = AsyncMock()
        up = MagicMock(spec=Update, effective_user=xss_user, message=msg, effective_chat=MagicMock(spec=Chat, id=xss_uid, type="private"))

        with patch("bot.settings.OWNER_ID", owner_uid), patch("bot.settings.BACKUP_CH_ID", -100111):
            await messages.handle_input_code(up, ctx, "CODEXSS1")

        sent_texts = [c.kwargs["text"] for c in ctx.bot.send_message.await_args_list]
        assert any("&lt;script&gt;alert(1)&lt;/script&gt; &amp; Co" in t for t in sent_texts)
        assert not any("<script>" in t for t in sent_texts)

        # 2. cmd_agratop escapes HTML in names
        up_top = MagicMock(spec=Update)
        up_top.effective_user = _make_user(owner_uid, first_name="Owner", username="own")
        up_top.message = MagicMock(spec=Message, text="/leaderboard", chat_id=owner_uid)
        up_top.message.reply_text = AsyncMock()
        await commands.cmd_agratop(up_top, _make_ctx(db, conn))
        top_text = up_top.message.reply_text.await_args.args[0]
        assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; Co" in top_text
        assert "<script>" not in top_text

        # 3. /pull escapes HTML chars from git output
        up_pull = MagicMock(spec=Update)
        up_pull.effective_user = _make_user(owner_uid, first_name="Owner", username="own")
        up_pull.message = MagicMock(spec=Message, text="/pull", chat_id=owner_uid)
        status_msg = MagicMock()
        status_msg.edit_text = AsyncMock()
        up_pull.message.reply_text = AsyncMock(return_value=status_msg)
        with patch("bot.handlers.commands.is_owner", return_value=True), patch("bot.handlers.commands._exec_git_pull", return_value="Updated <main> & origin"):
            await commands.cmd_pull(up_pull, _make_ctx(db, conn))
        pull_out = status_msg.edit_text.await_args.args[0]
        assert "&lt;main&gt; &amp; origin" in pull_out

        # 4. attendance rekap all escapes opener_name
        await db.open_attendance_session(conn, class_id="kod", title="Test", opened_by=owner_uid, chat_id=owner_uid)
        up_att = MagicMock(spec=Update)
        up_att.effective_user = _make_user(owner_uid, first_name="Owner", username="own")
        up_att.message = MagicMock(spec=Message, text="/presensi rekap all", chat_id=owner_uid)
        up_att.message.reply_text = AsyncMock()
        await attendance.cmd_presensi_router(up_att, _make_ctx(db, conn, args=["rekap", "all"]))
        att_out = up_att.message.reply_text.await_args.args[0]
        assert "Owner &lt;Top&gt;" in att_out

        # 5. tugas _post_or_update_channel escapes reject_reason
        tid = await db.create_task(conn, class_id="kod", title="Tugas <1>", created_by=owner_uid)
        sid = await db.submit_task(conn, task_id=tid, student_id=xss_uid, content="Jawaban <ok>")
        await db.review_submission(conn, sid, accept=False, reviewed_by=owner_uid, reason="Kurang <detail> & bukti")
        ctx_tugas = _make_ctx(db, conn)
        with patch.object(tugas, "TASK_CH_ID", -100222):
            await tugas._post_or_update_channel(ctx_tugas, db, conn, sid)
        posted_text = ctx_tugas.bot.send_message.await_args.kwargs["text"]
        assert "Kurang &lt;detail&gt; &amp; bukti" in posted_text

        # 6. pfp tutorial text no longer references Divisi PFP
        tut_text, _ = pfp.get_pfp_tutorial_text(True)
        assert "Divisi PFP" not in tut_text
        assert "Owner &amp; Admin" in tut_text

        # 7. ensure_choices_migrated cleans removed charyarthi_div_d_pr setting
        stats = await db.ensure_choices_migrated(conn, force=True)
        assert stats["bot_settings_cleaned"] >= 1
        cur = await conn.execute("SELECT setting_value FROM bot_settings WHERE setting_key = 'charyarthi_div_d_pr'")
        assert await cur.fetchone() is None
    finally:
        await conn.close()
