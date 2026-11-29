from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram import Chat, Message, Update, User

from bot import settings
from bot.database import (
    ROLE_ADMIN,
    ROLE_BEM,
    ROLE_INTERNAL,
    ROLE_MABA,
    ROLE_PUBLIC,
    ROLE_PURNA,
    ROLE_STUDENT,
)
from bot.handlers import ai, commands


def _make_update(
    text: str = "/ai halo",
    user_id: int = 12345,
    chat_type: str = "private",
    chat_id: int | None = None,
    reply_text: str | None = None,
) -> Update:
    update = MagicMock(spec=Update)
    user = MagicMock(spec=User)
    user.id = user_id
    user.username = "public_user"
    chat = MagicMock(spec=Chat)
    chat.id = chat_id if chat_id is not None else (user_id if chat_type == "private" else -100777)
    chat.type = chat_type
    chat.send_message = AsyncMock()

    msg = MagicMock(spec=Message)
    msg.text = text
    msg.chat_id = chat.id
    msg.chat = chat
    msg.from_user = user
    msg.reply_text = AsyncMock()
    msg.edit_text = AsyncMock()
    if reply_text is not None:
        rep = MagicMock(spec=Message)
        rep.text = reply_text
        rep.caption = None
        msg.reply_to_message = rep
    else:
        msg.reply_to_message = None

    update.effective_user = user
    update.effective_chat = chat
    update.message = msg
    return update


def _make_ctx(role: str | None = ROLE_STUDENT) -> MagicMock:
    ctx = MagicMock()
    db = AsyncMock()
    db.get_user = AsyncMock(return_value={"role": role} if role else None)
    ctx.application = MagicMock()
    ctx.application.bot_data = {"db": db, "conn": MagicMock()}
    return ctx


@pytest.fixture(autouse=True)
def _clean_ai_state(monkeypatch: pytest.MonkeyPatch):
    ai.clear_ai_sessions()
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "AIzaDummyKey")
    monkeypatch.setattr(settings, "GEMINI_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setattr(settings, "GEMINI_THINKING_LEVEL", "")
    monkeypatch.setattr(settings, "GEMINI_MAX_TOKENS", 1200)
    monkeypatch.setattr(settings, "AI_HISTORY_TURNS", 2)
    monkeypatch.setattr(settings, "AI_COOLDOWN_SEC", 5)
    monkeypatch.setattr(settings, "OWNER_ID", 99999)
    monkeypatch.setattr(settings, "ADMIN_IDS", set())
    yield
    ai.clear_ai_sessions()


def test_format_ai_html_and_chunking():
    raw = "Halo **kawan** <tag> & `x < y`\n```python\na = 1 < 2\n```\x00"
    formatted = ai.format_ai_html(raw)
    assert "<b>kawan</b>" in formatted
    assert "&lt;tag&gt; &amp;" in formatted
    assert "<code>x &lt; y</code>" in formatted
    assert "<pre><code>a = 1 &lt; 2</code></pre>" in formatted
    assert "\x00" not in formatted

    big = ("baris uji coba **tebal** <x>\n" * 80).strip()
    chunks = ai.split_ai_chunks(big, max_html_len=350)
    assert len(chunks) > 1
    assert "".join(chunks) == big
    for c in chunks:
        assert len(ai.format_ai_html(c)) <= 350


@pytest.mark.asyncio
async def test_pm_access_control_by_role_and_group_open():
    # PM ditolak untuk public, maba, purna, atau belum terdaftar
    for blocked_role in (None, ROLE_PUBLIC, ROLE_MABA, ROLE_PURNA):
        upd = _make_update("/ai halo", user_id=700, chat_type="private")
        await ai.cmd_ai(upd, _make_ctx(blocked_role))
        assert "khusus untuk" in upd.message.reply_text.call_args.args[0]

        upd_reset = _make_update("/ai_reset", user_id=700, chat_type="private")
        await ai.cmd_ai_reset(upd_reset, _make_ctx(blocked_role))
        assert "khusus untuk" in upd_reset.message.reply_text.call_args.args[0]

    # PM diizinkan untuk student, bem, internal, admin
    for allowed_role in (ROLE_STUDENT, ROLE_BEM, ROLE_INTERNAL, ROLE_ADMIN):
        upd = _make_update("/ai", user_id=701, chat_type="private")
        await ai.cmd_ai(upd, _make_ctx(allowed_role))
        assert "Cara pakai AI" in upd.message.reply_text.call_args.args[0]

    # Grup terbuka untuk siapa saja (0 DB read)
    grp_upd = _make_update("/ai", user_id=888, chat_type="supergroup", chat_id=-100111)
    ctx_no_db = MagicMock()
    ctx_no_db.application = MagicMock()
    ctx_no_db.application.bot_data = {}
    await ai.cmd_ai(grp_upd, ctx_no_db)
    assert "Cara pakai AI" in grp_upd.message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_cmd_ai_missing_key_and_empty_prompt(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    upd = _make_update("/ai halo", user_id=99999)
    await ai.cmd_ai(upd, _make_ctx(None))
    assert "belum diaktifkan" in upd.message.reply_text.call_args.args[0]


@pytest.mark.asyncio
async def test_cmd_ai_streaming_history_reply_context_cooldown_and_reset():
    async def _fake_sse(history, prompt):
        yield "Jawaban: "
        yield prompt.splitlines()[-1]

    placeholder = MagicMock(spec=Message)
    placeholder.edit_text = AsyncMock()
    placeholder.chat = MagicMock()

    with patch.object(ai, "_stream_gemini_sse", side_effect=_fake_sse) as mock_sse:
        # 1. User umum di grup dengan reply context
        upd1 = _make_update(
            "/ai jelaskan ini",
            user_id=101,
            chat_type="supergroup",
            chat_id=-100555,
            reply_text="Error pada line 10",
        )
        upd1.message.reply_text = AsyncMock(return_value=placeholder)
        await ai.cmd_ai(upd1, _make_ctx(ROLE_PUBLIC))

        sent_prompt = mock_sse.call_args.args[1]
        assert "Error pada line 10" in sent_prompt
        assert "jelaskan ini" in sent_prompt
        assert placeholder.edit_text.await_count >= 1
        assert len(ai._get_session(-100555, 101).history) == 2

        # 2. User berbeda di grup yang sama terisolasi riwayat & cooldown-nya
        upd_other = _make_update("/ai halo", user_id=202, chat_type="supergroup", chat_id=-100555)
        upd_other.message.reply_text = AsyncMock(return_value=placeholder)
        await ai.cmd_ai(upd_other, _make_ctx(ROLE_PUBLIC))
        assert len(ai._get_session(-100555, 202).history) == 2

        # 3. Cooldown memblokir pertanyaan cepat kedua dari user 101
        upd_fast = _make_update("/ai cepat", user_id=101, chat_type="supergroup", chat_id=-100555)
        await ai.cmd_ai(upd_fast, _make_ctx(ROLE_PUBLIC))
        assert "Tunggu" in upd_fast.message.reply_text.call_args.args[0]

        # 4. Owner di PM bebas cooldown
        upd_own1 = _make_update("/ai satu", user_id=99999)
        upd_own1.message.reply_text = AsyncMock(return_value=placeholder)
        await ai.cmd_ai(upd_own1, _make_ctx(None))
        upd_own2 = _make_update("/ai dua", user_id=99999)
        upd_own2.message.reply_text = AsyncMock(return_value=placeholder)
        await ai.cmd_ai(upd_own2, _make_ctx(None))
        assert len(ai._get_session(99999, 99999).history) == 4

        # 5. Reset di grup membersihkan history pemanggil saja
        upd_reset = _make_update("/ai_reset", user_id=101, chat_type="supergroup", chat_id=-100555)
        await ai.cmd_ai_reset(upd_reset, _make_ctx(ROLE_PUBLIC))
        assert len(ai._get_session(-100555, 101).history) == 0
        assert len(ai._get_session(-100555, 202).history) == 2


@pytest.mark.asyncio
async def test_cmd_ai_lock_guard_and_lru_eviction(monkeypatch: pytest.MonkeyPatch):
    sess = ai._get_session(-1001, 50)
    await sess.lock.acquire()
    try:
        upd = _make_update("/ai halo", user_id=50, chat_type="supergroup", chat_id=-1001)
        await ai.cmd_ai(upd, _make_ctx(ROLE_PUBLIC))
        assert "masih diproses" in upd.message.reply_text.call_args.args[0]
    finally:
        sess.lock.release()

    monkeypatch.setattr(ai, "MAX_AI_SESSIONS", 3)
    ai.clear_ai_sessions()
    for uid in (1, 2, 3, 4):
        ai._get_session(uid, uid)
    assert len(ai._sessions) == 3
    assert (1, 1) not in ai._sessions
    assert (4, 4) in ai._sessions


def test_help_for_roles_visibility():
    assert "/ai" in commands.help_for_role(ROLE_STUDENT, {})
    assert "/ai" in commands.help_for_role(ROLE_BEM, {})
    assert "/ai" in commands.help_for_role(ROLE_INTERNAL, {})
    assert "/ai" in commands.help_for_role(ROLE_ADMIN, {})
    assert "/ai" not in commands.help_for_role(ROLE_PUBLIC, {})
    assert "/ai" not in commands.help_for_role(ROLE_PURNA, {})


def test_build_gemini_payload_with_thinking_level(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(settings, "GEMINI_THINKING_LEVEL", "MINIMAL")
    payload = ai._build_gemini_payload([], "tes")
    assert payload["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "MINIMAL"}
