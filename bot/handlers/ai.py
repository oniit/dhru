"""Public /ai Gemini Q&A handler for Dhruva Bot (zero DB reads, per-user isolation)."""

from __future__ import annotations

import asyncio
from collections import OrderedDict, deque
from dataclasses import dataclass, field
import html
import json
import logging
import re
import time
from typing import AsyncIterator

import httpx
from telegram import Message, Update
from telegram.error import BadRequest, RetryAfter, TelegramError
from telegram.ext import ContextTypes

from bot import settings
from bot.database import (
    ROLE_ADMIN,
    ROLE_BEM,
    ROLE_INTERNAL,
    ROLE_OWNER,
    ROLE_STUDENT,
)
from .common import user_row

log = logging.getLogger(__name__)

PM_ALLOWED_AI_ROLES = frozenset({
    ROLE_OWNER,
    ROLE_ADMIN,
    ROLE_INTERNAL,
    ROLE_STUDENT,
    ROLE_BEM,
})

MAX_AI_HTML_CHARS = 3800
STREAM_EDIT_INTERVAL_SEC = 0.75
MAX_AI_SESSIONS = 500
GEMINI_ENDPOINT_TMPL = (
    "https://generativelanguage.googleapis.com/v1beta/models/{model}:streamGenerateContent?alt=sse"
)

_CODE_BLOCK_RE = re.compile(r"```(?:[a-zA-Z0-9_+-]*\n)?(.*?)```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")


@dataclass
class AiSession:
    """State percakapan in-memory terisolasi per (chat_id, user_id)."""

    history: deque[dict]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_request_ts: float = 0.0


_sessions: OrderedDict[tuple[int, int], AiSession] = OrderedDict()
_http_client: httpx.AsyncClient | None = None


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        _http_client = httpx.AsyncClient(timeout=httpx.Timeout(90.0, connect=15.0))
    return _http_client


async def close_ai_client() -> None:
    """Tutup HTTP client bersama saat bot shutdown."""
    global _http_client
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
        _http_client = None


def clear_ai_sessions() -> None:
    """Bersihkan seluruh cache sesi (berguna untuk isolasi unit test)."""
    _sessions.clear()


def _get_session(chat_id: int, user_id: int) -> AiSession:
    key = (chat_id, user_id)
    session = _sessions.get(key)
    turns = max(0, int(settings.AI_HISTORY_TURNS))
    maxlen = turns * 2
    if session is not None:
        _sessions.move_to_end(key)
        if session.history.maxlen != maxlen:
            session.history = deque(session.history, maxlen=maxlen)
        return session

    session = AiSession(history=deque(maxlen=maxlen))
    _sessions[key] = session
    while len(_sessions) > MAX_AI_SESSIONS:
        _sessions.popitem(last=False)
    return session


def format_ai_html(text: str) -> str:
    """Konversi ringan Markdown (code block, inline code, bold) menjadi HTML Telegram yang aman."""
    if not text:
        return ""
    text = text.replace("\x00", "")
    placeholders: list[str] = []

    def _stash(snippet: str) -> str:
        idx = len(placeholders)
        placeholders.append(snippet)
        return f"\x00PH{idx}\x00"

    def _repl_code_block(match: re.Match[str]) -> str:
        body = html.escape(match.group(1).strip("\n"))
        return _stash(f"<pre><code>{body}</code></pre>")

    def _repl_inline_code(match: re.Match[str]) -> str:
        body = html.escape(match.group(1))
        return _stash(f"<code>{body}</code>")

    working = _CODE_BLOCK_RE.sub(_repl_code_block, text)
    working = _INLINE_CODE_RE.sub(_repl_inline_code, working)
    escaped = html.escape(working)
    escaped = _BOLD_RE.sub(r"<b>\1</b>", escaped)

    for idx, snippet in enumerate(placeholders):
        escaped = escaped.replace(f"\x00PH{idx}\x00", snippet)
    return escaped


def split_ai_chunks(text: str, max_html_len: int = MAX_AI_HTML_CHARS) -> list[str]:
    """Pecah teks panjang agar hasil format_ai_html tidak melewati limit Telegram."""
    if not text:
        return []
    chunks: list[str] = []
    remaining = text
    while remaining:
        if len(format_ai_html(remaining)) <= max_html_len:
            chunks.append(remaining)
            break

        lo, hi = 1, min(len(remaining), max_html_len)
        best = 1
        while lo <= hi:
            mid = (lo + hi) // 2
            if len(format_ai_html(remaining[:mid])) <= max_html_len:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1

        nl = remaining.rfind("\n", max(1, best // 2), best + 1)
        cut = nl + 1 if nl > 0 else best
        chunks.append(remaining[:cut])
        remaining = remaining[cut:]
    return chunks


def _build_gemini_payload(history: list[dict], prompt: str) -> dict:
    contents = list(history)
    contents.append({"role": "user", "parts": [{"text": prompt}]})
    gen_cfg: dict = {
        "maxOutputTokens": max(64, int(settings.GEMINI_MAX_TOKENS)),
    }
    thinking_level = getattr(settings, "GEMINI_THINKING_LEVEL", "").strip().upper()
    if thinking_level in ("MINIMAL", "LOW", "MEDIUM", "HIGH"):
        gen_cfg["thinkingConfig"] = {"thinkingLevel": thinking_level}
    payload: dict = {
        "contents": contents,
        "generationConfig": gen_cfg,
    }
    if settings.GEMINI_SYSTEM_PROMPT:
        payload["systemInstruction"] = {"parts": [{"text": settings.GEMINI_SYSTEM_PROMPT}]}
    return payload


async def _stream_gemini_sse(history: list[dict], prompt: str) -> AsyncIterator[str]:
    """Stream potongan teks jawaban langsung dari Gemini REST API (SSE)."""
    api_key = settings.GEMINI_API_KEY.strip()
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY belum diatur.")

    model = settings.GEMINI_MODEL.strip() or "gemini-3.5-flash-lite"
    url = GEMINI_ENDPOINT_TMPL.format(model=model)
    headers = {
        "Content-Type": "application/json",
        "x-goog-api-key": api_key,
    }
    payload = _build_gemini_payload(history, prompt)
    client = _get_http_client()

    async with client.stream("POST", url, headers=headers, json=payload) as resp:
        if resp.status_code != 200:
            body = (await resp.aread()).decode("utf-8", errors="replace")[:250]
            if resp.status_code == 429:
                raise RuntimeError("Kuota AI sedang sibuk (rate limit). Coba lagi beberapa saat.")
            raise RuntimeError(f"Gemini API error ({resp.status_code}): {body}")

        async for line in resp.aiter_lines():
            if not line or not line.startswith("data:"):
                continue
            raw_json = line[5:].strip()
            if not raw_json or raw_json == "[DONE]":
                continue
            try:
                data = json.loads(raw_json)
            except json.JSONDecodeError:
                continue

            for cand in data.get("candidates") or []:
                content = cand.get("content") or {}
                parts_text = [
                    part["text"]
                    for part in (content.get("parts") or [])
                    if isinstance(part, dict) and part.get("text") and not part.get("thought")
                ]
                if parts_text:
                    yield "".join(parts_text)


async def _safe_edit(msg: Message, html_text: str, *, plain_fallback: str | None = None) -> None:
    if not html_text.strip():
        return
    for attempt in range(2):
        try:
            await msg.edit_text(html_text, parse_mode="HTML")
            return
        except RetryAfter as exc:
            await asyncio.sleep(float(exc.retry_after) + 0.5)
        except BadRequest as exc:
            if "message is not modified" in str(exc).lower():
                return
            if plain_fallback and attempt == 0:
                try:
                    await msg.edit_text(plain_fallback[:4000])
                    return
                except Exception:
                    pass
            raise
        except TelegramError:
            if attempt == 1:
                raise
            await asyncio.sleep(0.5)


async def _sync_tail(
    active_msg: Message,
    full_text: str,
    committed_len: int,
) -> tuple[Message, int]:
    remaining = full_text[committed_len:]
    chunks = split_ai_chunks(remaining, MAX_AI_HTML_CHARS)
    if not chunks:
        return active_msg, committed_len

    for prefix_chunk in chunks[:-1]:
        if prefix_chunk.strip():
            await _safe_edit(
                active_msg,
                format_ai_html(prefix_chunk),
                plain_fallback=prefix_chunk,
            )
            active_msg = await active_msg.chat.send_message("...")
        committed_len += len(prefix_chunk)

    tail_text = chunks[-1]
    if tail_text.strip():
        await _safe_edit(
            active_msg,
            format_ai_html(tail_text),
            plain_fallback=tail_text,
        )
    return active_msg, committed_len


def _extract_prompt(update: Update) -> str:
    msg = update.message
    if not msg:
        return ""
    raw_text = (msg.text or "").strip()
    parts = raw_text.split(maxsplit=1)
    user_query = parts[1].strip() if len(parts) > 1 else ""

    reply_text = ""
    if msg.reply_to_message:
        reply_text = (msg.reply_to_message.text or msg.reply_to_message.caption or "").strip()

    if reply_text and user_query:
        return f"Konteks pesan yang dibalas:\n{reply_text[:2000]}\n\nPertanyaan:\n{user_query}"
    if reply_text:
        return reply_text[:2500]
    return user_query


async def _is_ai_allowed(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """Izinkan semua user di grup; di PM hanya Owner, Admin, Internal, dan Shishya."""
    chat = update.effective_chat
    user = update.effective_user
    if not chat or not user:
        return False
    if chat.type != "private":
        return True
    if settings.is_admin_elevated(user.id):
        return True

    bot_data = getattr(getattr(context, "application", None), "bot_data", None) or {}
    db = bot_data.get("db")
    conn = bot_data.get("conn")
    if db is None or conn is None:
        return False

    row = await user_row(conn, db, user.id)
    return bool(row and row.get("role") in PM_ALLOWED_AI_ROLES)


async def cmd_ai(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler /ai <pertanyaan>: bebas di grup, di PM khusus Internal/Admin/Owner/Shishya."""
    if not update.effective_user or not update.effective_chat or not update.message:
        return

    if not await _is_ai_allowed(update, context):
        await update.message.reply_text(
            "Fitur <code>/ai</code> di chat pribadi khusus untuk <b>Shishya dan Charya</b>.\n"
            "Anda tetap dapat menggunakan <code>/ai</code> di dalam grup.",
            parse_mode="HTML",
        )
        return

    if not settings.GEMINI_API_KEY.strip():
        await update.message.reply_text(
            "Fitur <code>/ai</code> belum diaktifkan oleh pengelola.",
            parse_mode="HTML",
        )
        return

    prompt = _extract_prompt(update)
    if not prompt:
        await update.message.reply_text(
            "💡 <b>Cara pakai AI Tanya-Jawab:</b>\n"
            "• <code>/ai &lt;pertanyaan&gt;</code> — Tanya apa saja ke AI\n"
            "• Atau reply pesan tertentu lalu ketik <code>/ai &lt;pertanyaan&gt;</code>\n"
            "• <code>/ai_reset</code> — Reset topik percakapan Anda di chat ini",
            parse_mode="HTML",
        )
        return

    uid = update.effective_user.id
    cid = update.effective_chat.id
    session = _get_session(cid, uid)

    if session.lock.locked():
        await update.message.reply_text("⏳ Sebentar, pertanyaan Anda sebelumnya masih diproses.")
        return

    cooldown = max(0, int(settings.AI_COOLDOWN_SEC))
    now = time.monotonic()
    if cooldown > 0 and session.last_request_ts > 0 and not settings.is_owner(uid):
        wait_left = cooldown - (now - session.last_request_ts)
        if wait_left > 0:
            await update.message.reply_text(
                f"⏳ Tunggu {max(1, int(wait_left + 0.99))} detik sebelum bertanya lagi."
            )
            return

    async with session.lock:
        session.last_request_ts = time.monotonic()
        placeholder = await update.message.reply_text("💭 Sedang berpikir...")
        acc: list[str] = []
        last_edit_ts = 0.0
        active_msg = placeholder
        committed_len = 0

        try:
            async for delta in _stream_gemini_sse(list(session.history), prompt):
                acc.append(delta)
                full_text = "".join(acc)
                if (
                    full_text[committed_len:].strip()
                    and (time.monotonic() - last_edit_ts) >= STREAM_EDIT_INTERVAL_SEC
                ):
                    active_msg, committed_len = await _sync_tail(
                        active_msg, full_text, committed_len
                    )
                    last_edit_ts = time.monotonic()

            final_text = "".join(acc).strip()
            if not final_text:
                raise RuntimeError("AI tidak menghasilkan jawaban.")

            await _sync_tail(active_msg, final_text, committed_len)
        except Exception as exc:
            log.warning("Gagal memproses /ai uid=%s cid=%s: %s", uid, cid, exc)
            await _safe_edit(
                active_msg,
                f"❌ <b>Gagal memproses:</b> <code>{html.escape(str(exc)[:400])}</code>",
            )
            return

        if settings.AI_HISTORY_TURNS > 0:
            session.history.append({"role": "user", "parts": [{"text": prompt}]})
            session.history.append({"role": "model", "parts": [{"text": final_text}]})


async def cmd_ai_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Reset riwayat percakapan /ai milik pemanggil di chat saat ini."""
    if not update.effective_user or not update.effective_chat or not update.message:
        return
    if not await _is_ai_allowed(update, context):
        await update.message.reply_text(
            "Fitur <code>/ai_reset</code> di chat pribadi khusus untuk <b>Shishya dan Charya.</b>.",
            parse_mode="HTML",
        )
        return
    cid = update.effective_chat.id
    uid = update.effective_user.id
    session = _sessions.get((cid, uid))
    if session and session.lock.locked():
        await update.message.reply_text("⏳ Tunggu jawaban aktif selesai sebelum /ai_reset.")
        return
    if session:
        session.history.clear()
    await update.message.reply_text("🔄 Riwayat obrolan <code>/ai</code> Anda di chat ini telah di-reset.", parse_mode="HTML")
