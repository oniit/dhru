"""
Handler untuk perintah /pfp.
Mem-forward postingan dari channel Telegram ke KEEP_CH_ID (single atau rentang 'link to link').
Menampilkan tutorial dan sub-menu khusus owner (pfp daily & pfp weekly).
"""

from __future__ import annotations

import asyncio
import html
import inspect
import json
import logging
import re
import time
import weakref
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, RetryAfter
from telegram.ext import ContextTypes

from bot.database import Database, ROLE_ADMIN, ROLE_INTERNAL, ROLE_OWNER
from bot.settings import KEEP_CH_ID, OWNER_ID, POST_CH_ID, is_owner, is_admin_elevated
from bot.timefmt import TZ, get_today_wib

log = logging.getLogger(__name__)


def _db(context: ContextTypes.DEFAULT_TYPE) -> Database:
    return context.application.bot_data.get("db") or context.bot_data.get("db")


def _conn(context: ContextTypes.DEFAULT_TYPE):
    return context.application.bot_data.get("conn") or context.bot_data.get("conn")


_pfp_user_locks_by_loop: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
_pfp_user_locks_fallback: dict[int, asyncio.Lock] = {}


def _pfp_user_locks() -> dict[int, asyncio.Lock]:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return _pfp_user_locks_fallback
    return _pfp_user_locks_by_loop.setdefault(loop, {})


def parse_telegram_post_link(link: str) -> tuple[str | int, int] | None:
    """
    Mengurai tautan postingan channel Telegram.
    Mengembalikan (channel_identifier, message_id) atau None jika tidak valid.
    channel_identifier berupa:
      - '@username' untuk channel publik
      - -100xxxxxxxxxx (int) untuk channel privat
    Mendukung format standar (t.me/...), preview publik (t.me/s/...), privat (t.me/c/...),
    serta tautan topik forum (t.me/c/<id>/<topic_id>/<msg_id>).
    """
    if not link:
        return None
    raw = link.strip().strip("<>()[]\"'`").strip()
    if any(ch.isspace() for ch in raw):
        return None
    if "?" in raw:
        raw = raw.split("?", 1)[0]
    if "#" in raw:
        raw = raw.split("#", 1)[0]
    raw = raw.rstrip("/")

    # Channel privat: t.me/c/<channel_id>/<msg_id> atau t.me/s/c/<channel_id>/<topic>/<msg_id>
    m_priv = re.fullmatch(
        r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?c/(\d+)/(?:\d+/)?(\d+)",
        raw,
        re.IGNORECASE,
    )
    if m_priv:
        ch_num = m_priv.group(1)
        msg_id = int(m_priv.group(2))
        return int(f"-100{ch_num}"), msg_id

    # Channel publik: t.me/<channel_username>/<msg_id> atau t.me/s/<channel_username>/<topic>/<msg_id>
    m_pub = re.fullmatch(
        r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me)/(?:s/)?([a-zA-Z0-9_]+)/(?:\d+/)?(\d+)",
        raw,
        re.IGNORECASE,
    )
    if m_pub:
        username = m_pub.group(1).lower()
        if username not in ("c", "s", "joinchat", "share", "addstickers"):
            msg_id = int(m_pub.group(2))
            return f"@{username}", msg_id

    return None


def parse_pfp_args(args: list[str]) -> tuple[str, any]:
    """
    Membedah argumen dari perintah /pfp.
    Returns:
      - ('TUTOR', None) jika argumen kosong
      - ('DAILY', None) jika 'daily'
      - ('WEEKLY', None) jika 'weekly'
      - ('POST', None) jika 'post' / 'flush' / 'kirim' / 'forward' / 'manual'
      - ('RANGE', (link1, link2)) jika ada pemisah rentang ('to', '-', 'sampai', 's/d', 'sd')
      - ('SINGLE', link) jika tautan tunggal
      - ('INVALID', None) jika tidak dikenali
    """
    raw = " ".join(args).strip()
    if not raw:
        return "TUTOR", None

    low = raw.lower()
    if low == "daily":
        return "DAILY", None
    if low == "weekly":
        return "WEEKLY", None
    if low in ("post", "flush", "kirim", "forward", "manual"):
        return "POST", None

    parts = re.split(
        r"\s+(?:to|-|sampai|s/d|sd)\s+|-(?=https?://|www\.|t\.me|telegram\.me)",
        raw,
        flags=re.IGNORECASE,
    )
    if len(parts) == 2:
        p1, p2 = parts[0].strip(), parts[1].strip()
        if any(ch.isspace() for ch in p1) or any(ch.isspace() for ch in p2):
            return "INVALID", None
        return "RANGE", (p1, p2)
    elif len(parts) == 1:
        tok = parts[0].strip()
        if any(ch.isspace() for ch in tok):
            return "INVALID", None
        return "SINGLE", tok
    else:
        return "INVALID", None


def _row_val(row, key: str, default=None):
    """Membaca kolom dari dict, sqlite3.Row, maupun AiosqliteRowMock secara aman."""
    if not row:
        return default
    if isinstance(row, dict):
        return row.get(key, default)
    if hasattr(row, "keys") and key in row.keys():
        return row[key]
    try:
        return row[key]
    except Exception:
        return default


async def _forward_via_userbot_ipc(
    conn,
    db: Database,
    from_chat: str | int,
    start_id: int,
    end_id: int,
    timeout: float | None = None,
    *,
    message_ids: list[int] | None = None,
) -> int:
    """Fallback mem-forward pesan menggunakan userbot (checker.py) via IPC."""
    if not conn or not db:
        return 0
    if message_ids is not None:
        clean_ids = sorted(set(int(x) for x in message_ids))
        if not clean_ids:
            return 0
        action_str = f"FORWARD_IDS:{from_chat}:{','.join(str(x) for x in clean_ids)}"
        span = len(clean_ids)
    else:
        action_str = f"FORWARD:{from_chat}:{start_id}:{end_id}"
        span = max(0, end_id - start_id)

    if timeout is None:
        timeout = min(90.0, max(25.0, 25.0 + span * 0.5))
    try:
        req_id = await db.create_userbot_request(conn, "0", action_str)
        start_time = time.monotonic()
        # Polling setiap 1.0 detik hingga timeout (menjaga efisiensi kuota Turso)
        while time.monotonic() - start_time < timeout:
            await asyncio.sleep(1.0)
            req_row = await db.get_userbot_request(conn, req_id)
            if req_row:
                status = _row_val(req_row, "status")
                if status == "DONE":
                    res_raw = _row_val(req_row, "result", "{}") or "{}"
                    try:
                        res = json.loads(res_raw)
                        return int(res.get("forwarded", 0))
                    except Exception:
                        return 1
                elif status == "ERROR":
                    log.warning("Userbot IPC request %s failed: %s", req_id, _row_val(req_row, "result"))
                    break
        log.warning("Userbot IPC request %s timed out after %.1fs", req_id, timeout)
    except Exception as e:
        log.warning("Gagal forward via userbot IPC: %s", e)
    return 0


async def _scan_range_via_userbot_ipc(
    conn,
    db: Database,
    from_chat: str | int,
    start_id: int,
    end_id: int,
    timeout: float = 20.0,
) -> tuple[list[int], bool, str | None]:
    """Pindai daftar message_id yang benar-benar ada dalam rentang lebar via userbot (checker.py)."""
    if not conn or not db:
        return [], False, "Database tidak terhubung"
    try:
        req_id = await db.create_userbot_request(
            conn, "0", f"SCAN_RANGE:{from_chat}:{start_id}:{end_id}"
        )
        start_time = time.monotonic()
        while time.monotonic() - start_time < timeout:
            await asyncio.sleep(1.0)
            req_row = await db.get_userbot_request(conn, req_id)
            if not req_row:
                continue
            status = _row_val(req_row, "status")
            if status == "DONE":
                res_raw = _row_val(req_row, "result", "{}") or "{}"
                try:
                    res = json.loads(res_raw)
                except Exception:
                    return [], False, "Respons userbot tidak valid"
                raw_ids = res.get("ids") or []
                ids = sorted(set(int(x) for x in raw_ids))
                exceeded = bool(res.get("exceeded", False)) or len(ids) > 100
                return ([] if exceeded else ids), exceeded, None
            if status == "ERROR":
                err_txt = str(_row_val(req_row, "result") or "Error tidak diketahui")
                return [], False, err_txt
        return [], False, "Waktu tunggu habis (userbot checker tidak merespons)"
    except Exception as e:
        log.warning("Gagal scan range via userbot IPC: %s", e)
        return [], False, str(e)


async def forward_posts_to_keep(
    bot,
    conn,
    db: Database,
    keep_ch_id: int,
    from_chat: str | int,
    start_id: int,
    end_id: int,
    *,
    message_ids: list[int] | None = None,
) -> tuple[int, str | None]:
    """
    Mem-forward postingan dari channel ke KEEP_CH_ID.
    Mendukung pesan tunggal, rentang pesan, maupun daftar message_id eksplisit.
    Returns: (forwarded_count, error_msg)
    """
    explicit_ids = message_ids is not None
    if explicit_ids:
        all_ids = sorted(set(int(x) for x in (message_ids or [])))
        if not all_ids:
            return 0, "Tidak ada pesan untuk diforward."
    else:
        all_ids = list(range(start_id, end_id + 1))

    if len(all_ids) == 1:
        single_id = all_ids[0]
        try:
            await bot.forward_message(
                chat_id=keep_ch_id,
                from_chat_id=from_chat,
                message_id=single_id,
            )
            return 1, None
        except Exception as e:
            err_str = str(e)
            log.warning("Bot single forward failed for %s:%s: %s", from_chat, single_id, err_str)
            if conn and db:
                if explicit_ids:
                    ipc_count = await _forward_via_userbot_ipc(
                        conn, db, from_chat, start_id, end_id, message_ids=all_ids
                    )
                else:
                    ipc_count = await _forward_via_userbot_ipc(
                        conn, db, from_chat, start_id, end_id
                    )
                if ipc_count > 0:
                    return ipc_count, None
            return 0, err_str

    forwarded_count = 0

    try:
        # Batch forward (Telegram Bot API mendukung hingga 100 ID per panggilan)
        res = await bot.forward_messages(
            chat_id=keep_ch_id,
            from_chat_id=from_chat,
            message_ids=all_ids,
        )
        forwarded_count = len(res)
        return forwarded_count, None
    except Exception as fe:
        fe_str = str(fe).lower()
        log.warning("Batch forward failed (%s), trying individual fallback", fe)
        if not ("chat not found" in fe_str or "forbidden" in fe_str or "bot was blocked" in fe_str):
            for mid in all_ids:
                for attempt in range(2):
                    try:
                        await bot.forward_message(
                            chat_id=keep_ch_id,
                            from_chat_id=from_chat,
                            message_id=mid,
                        )
                        forwarded_count += 1
                        await asyncio.sleep(0.15)
                        break
                    except RetryAfter as ra:
                        if attempt == 0:
                            await asyncio.sleep(min(int(getattr(ra, "retry_after", 1) or 1) + 1, 30))
                            continue
                        break
                    except Exception as se:
                        se_str = str(se).lower()
                        if "chat not found" in se_str or "forbidden" in se_str:
                            break
                        break
                else:
                    continue
                if forwarded_count == 0 and any(k in fe_str for k in ("chat not found", "forbidden")):
                    break

    if forwarded_count == 0 and conn and db:
        if explicit_ids:
            ipc_count = await _forward_via_userbot_ipc(
                conn, db, from_chat, start_id, end_id, message_ids=all_ids
            )
        else:
            ipc_count = await _forward_via_userbot_ipc(conn, db, from_chat, start_id, end_id)
        if ipc_count > 0:
            return ipc_count, None

    err_msg = None if forwarded_count > 0 else "Gagal mem-forward pesan."
    return forwarded_count, err_msg


_PFP_TUTORIAL_TEXT = (
    "📖 <b>Panduan Penggunaan Perintah /pfp</b>\n\n"
    "Perintah <code>/pfp</code> dapat digunakan di private chat maupun grup "
    "untuk mem-forward postingan dari channel Telegram ke channel penyimpanan (KEEP).\n\n"
    "<b>Format Perintah:</b>\n"
    "1️⃣ <b>Forward 1 Post:</b>\n"
    "<code>/pfp &lt;link_post&gt;</code>\n"
    "<i>Contoh:</i> <code>/pfp https://t.me/namachannel/123</code>\n\n"
    "2️⃣ <b>Forward Banyak Post (Rentang):</b>\n"
    "<code>/pfp &lt;link_awal&gt; to &lt;link_akhir&gt;</code>\n"
    "<i>Contoh:</i> <code>/pfp https://t.me/namachannel/100 to https://t.me/namachannel/120</code>\n\n"
    "<b>Catatan:</b>\n"
    "• Setiap 1 post yang berhasil diforward otomatis mendapatkan <b>+1 Agra</b>.\n"
    "• Tautan awal dan akhir harus berasal dari channel yang sama.\n"
    "• Maksimal forward 100 post aktif dalam sekali perintah (jika selisih ID &gt; 100 karena banyak post terhapus, bot otomatis menyaring post yang masih ada).\n"
    "• Mendukung link publik (<code>t.me/channel/123</code>) dan privat (<code>t.me/c/12345/123</code>).\n"
    "• Mendukung <b>Akun Kerja</b>: jika akun ini ditautkan lewat <code>/link_kerja</code>, reward Agra & log <code>/pfp</code> otomatis masuk ke Akun Utama."
)

_PFP_OWNER_SUFFIX = (
    "👑 <b>Sub Menu Khusus Owner &amp; Admin:</b>\n"
    "• <b>PFP Daily:</b> Rekap pengguna yang forward post hari ini beserta jumlahnya.\n"
    "• <b>PFP Weekly:</b> Rekapan ringkas statistik forward 7 hari terakhir.\n"
    "• <b>Post Keep (Manual):</b> Forward langsung postingan KEEP ke @DhruvaPoster & hapus dari penyimpanan (<code>/post_keep</code> atau <code>/pfp post</code>).\n"
    "<i>(Jadwal kloter otomatis: <b>15:00 WIB</b> dan <b>17:59 WIB</b>)</i>"
)

_PFP_OWNER_KEYBOARD = InlineKeyboardMarkup(
    [
        [
            InlineKeyboardButton("📊 PFP Daily", callback_data="pfp:daily"),
            InlineKeyboardButton("📅 PFP Weekly", callback_data="pfp:weekly"),
        ],
        [
            InlineKeyboardButton("🚀 Post Manual (/post_keep)", callback_data="pfp:post"),
        ],
    ]
)

def get_pfp_tutorial_text(is_user_owner: bool) -> tuple[str, InlineKeyboardMarkup | None]:
    """Menghasilkan teks panduan dan markup tombol untuk perintah /pfp."""
    if is_user_owner:
        return _PFP_TUTORIAL_TEXT + "\n\n" + _PFP_OWNER_SUFFIX, _PFP_OWNER_KEYBOARD
    return _PFP_TUTORIAL_TEXT, None


def format_pfp_user_post_summary(today: int, total: int) -> str:
    """Hari ini (WIB) dan total post ter-forward. Tanpa riwayat harian."""
    return f"📦 <b>Post kamu</b>\nHari ini: <b>{today}</b>\nTotal: <b>{total}</b>"


async def get_pfp_user_post_summary(conn, db: Database | None, user_id: int) -> str:
    """Ambil rekap post user. Kosong jika DB tidak siap, supaya panduan tetap terkirim."""
    if not conn or not db or not hasattr(db, "get_pfp_user_post_counts"):
        return ""
    today = get_today_wib()
    start_ts = datetime.combine(today, datetime.min.time(), tzinfo=TZ).timestamp()
    end_ts = datetime.combine(today, datetime.max.time(), tzinfo=TZ).timestamp()
    try:
        row = await db.get_pfp_user_post_counts(conn, user_id, start_ts, end_ts)
    except Exception as e:
        log.warning("Gagal mengambil rekap post /pfp user %s: %s", user_id, e)
        return ""
    if not isinstance(row, dict):
        return ""
    return format_pfp_user_post_summary(int(row.get("today") or 0), int(row.get("total") or 0))


async def build_pfp_guide_message(conn, db, uid: int) -> tuple[str, InlineKeyboardMarkup | None]:
    """
    Balasan /pfp tanpa argumen.
    Urutan: panduan, rekap post user, catatan akun kerja, lalu teks khusus owner/admin di paling bawah.
    """
    owner_flag = is_owner(uid)
    text = _PFP_TUTORIAL_TEXT
    credit_uid, is_work_account = await resolve_pfp_credit_user_id(conn, db, uid)
    summary = await get_pfp_user_post_summary(conn, db, credit_uid)
    if summary:
        text += "\n\n" + summary
    if is_work_account:
        text += (
            "\n\n🔗 <b>Status Akun Kerja:</b> Akun ini sedang tertaut ke Akun Utama. "
            "Setiap forward <code>/pfp</code> dan reward Agra otomatis masuk ke Akun Utama."
        )
    kb: InlineKeyboardMarkup | None = None
    if owner_flag:
        text += "\n\n" + _PFP_OWNER_SUFFIX
        kb = _PFP_OWNER_KEYBOARD
    elif await is_authorized_pfp_admin(conn, db, uid):
        text += (
            "\n\n🛠️ <b>Perintah Pengelola (Owner / Admin):</b>\n"
            "• Ketik <code>/post_keep</code> atau <code>/pfp post</code> untuk mem-forward postingan di KEEP ke @DhruvaPoster secara manual dan langsung menghapusnya dari penyimpanan.\n"
            "<i>(Jadwal kloter otomatis: <b>15:00 WIB</b> dan <b>17:59 WIB</b>)</i>"
        )
        kb = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🚀 Post Manual (/post_keep)", callback_data="pfp:post")]]
        )
    return text, kb


async def get_pfp_daily_content(conn, db: Database) -> tuple[str, InlineKeyboardMarkup]:
    """Menghasilkan konten rekap harian PFP untuk hari ini."""
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="pfp:daily"),
                InlineKeyboardButton("📅 PFP Weekly", callback_data="pfp:weekly"),
            ],
            [
                InlineKeyboardButton("🔙 Panduan /pfp", callback_data="pfp:menu"),
            ],
        ]
    )

    if not conn or not db:
        return "⚠️ <i>Database belum terhubung.</i>", keyboard

    today = get_today_wib()
    start_ts = datetime.combine(today, datetime.min.time(), tzinfo=TZ).timestamp()
    end_ts = datetime.combine(today, datetime.max.time(), tzinfo=TZ).timestamp()

    rows = await db.get_pfp_daily_stats(conn, start_ts, end_ts)

    lines = [
        "📊 <b>Laporan PFP Daily (Hari Ini)</b>",
        f"📅 <i>{today.strftime('%d/%m/%Y')}</i>\n",
    ]

    if not rows:
        lines.append("<i>Belum ada pengguna yang mem-forward post hari ini.</i>")
    else:
        lines.append("<b>Daftar Pengguna:</b>")
        total_posts_sum = 0
        truncated = False
        current_len = sum(len(l) for l in lines)
        for idx, r in enumerate(rows, start=1):
            fn = (r.get("first_name") or "").strip()
            un = (r.get("username") or "").strip()
            uid = r["user_id"]
            posts = int(r["total_posts"] or 0)
            cmds = int(r["total_commands"] or 0)
            total_posts_sum += posts

            if un:
                user_lbl = f"<b>{html.escape(fn or un)}</b> (@{html.escape(un)})"
            elif fn:
                user_lbl = f"<b>{html.escape(fn)}</b> (<code>{uid}</code>)"
            else:
                user_lbl = f"Pengguna (<code>{uid}</code>)"

            entry_line = f"{idx}. {user_lbl} — <b>{posts}</b> post ({cmds}x fwd)"
            if not truncated:
                if current_len + len(entry_line) > 3300:
                    remaining = len(rows) - idx + 1
                    lines.append(f"<i>...dan {remaining} pengguna lainnya.</i>")
                    truncated = True
                else:
                    lines.append(entry_line)
                    current_len += len(entry_line)

        lines.append("\n━━━━━━━━━━━━━━━━━━━")
        lines.append(f"👥 <b>Total Pengguna:</b> {len(rows)} orang")
        lines.append(f"📦 <b>Total Post Ter-forward:</b> {total_posts_sum} post")

    return "\n".join(lines), keyboard


async def get_pfp_weekly_content(conn, db: Database) -> tuple[str, InlineKeyboardMarkup]:
    """Menghasilkan konten rekap mingguan PFP untuk 7 hari terakhir."""
    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🔄 Refresh", callback_data="pfp:weekly"),
                InlineKeyboardButton("📊 PFP Daily", callback_data="pfp:daily"),
            ],
            [
                InlineKeyboardButton("🔙 Panduan /pfp", callback_data="pfp:menu"),
            ],
        ]
    )

    if not conn or not db:
        return "⚠️ <i>Database belum terhubung.</i>", keyboard

    today = get_today_wib()
    days = [today - timedelta(days=i) for i in range(6, -1, -1)]
    start_ts = datetime.combine(days[0], datetime.min.time(), tzinfo=TZ).timestamp()
    end_ts = datetime.combine(days[-1], datetime.max.time(), tzinfo=TZ).timestamp()

    rows = await db.get_pfp_weekly_stats(conn, start_ts, end_ts)

    day_map: dict[any, dict] = {d: {"users": set(), "posts": 0} for d in days}
    for r in rows:
        row_date = datetime.fromtimestamp(r["created_at"], tz=TZ).date()
        if row_date in day_map:
            day_map[row_date]["users"].add(r["user_id"])
            day_map[row_date]["posts"] += int(r["forwarded_count"] or 0)

    lines = [
        "📅 <b>Rekapan PFP Weekly (7 Hari Terakhir)</b>",
        f"Periode: <i>{days[0].strftime('%d/%m/%Y')} – {days[-1].strftime('%d/%m/%Y')}</i>\n",
    ]

    all_users = set()
    total_week_posts = 0

    for d in days:
        u_count = len(day_map[d]["users"])
        p_count = day_map[d]["posts"]
        all_users.update(day_map[d]["users"])
        total_week_posts += p_count

        d_str = d.strftime("%d/%m/%Y")
        tag = " <i>(Hari Ini)</i>" if d == today else ""

        if p_count > 0:
            lines.append(f"• <b>{d_str}{tag}:</b> {u_count} user • <b>{p_count}</b> post")
        else:
            lines.append(f"• <b>{d_str}{tag}:</b> — (0 post)")

    lines.append("\n━━━━━━━━━━━━━━━━━━━")
    lines.append(f"👥 <b>Total Pengguna Unik:</b> {len(all_users)} orang")
    lines.append(f"📦 <b>Total Seluruh Post:</b> {total_week_posts} post")

    return "\n".join(lines), keyboard


async def is_authorized_pfp_admin(conn, db: Database, uid: int) -> bool:
    """Mengecek apakah user memiliki wewenang untuk mengeksekusi posting manual KEEP (Owner atau Admin)."""
    if is_owner(uid) or is_admin_elevated(uid):
        return True
    if not conn or not db:
        return False
    try:
        user = await db.get_user(conn, uid)
        if not user:
            return False
        role = user["role"]
        if role in (ROLE_OWNER, ROLE_ADMIN):
            return True
    except Exception as e:
        log.warning("Error checking pfp admin authorization for uid %s: %s", uid, e)
    return False


def _format_manual_post_result(forwarded_count: int, err: str | None) -> str:
    """Memformat pesan hasil eksekusi forward manual KEEP -> POSTER."""
    if err:
        return f"❌ <b>Gagal memproses forward manual:</b>\n{html.escape(str(err))}"
    if forwarded_count > 0:
        return (
            f"✅ <b>Forward Manual Berhasil!</b>\n\n"
            f"• Jumlah: <b>{forwarded_count}</b> post diforward ke <b>@DhruvaPoster</b>\n"
            f"• Status: Seluruh pesan berhasil dihapus dari channel penyimpanan (KEEP) agar tidak ter-post ulang."
        )
    return "ℹ️ <b>Tidak ada pesan baru</b> di channel penyimpanan (KEEP) untuk diforward saat ini."


async def cmd_post_keep(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """
    Perintah manual untuk mem-forward postingan dari KEEP_CH_ID ke POST_CH_ID
    dan langsung menghapusnya dari channel penyimpanan (KEEP).
    Dapat digunakan kapan saja oleh Owner/Admin/Staff PFP (misal untuk postingan susulan/terlambat).
    """
    if not update.effective_user or not update.effective_message:
        return

    uid = update.effective_user.id
    conn = _conn(context)
    db = _db(context)

    if not await is_authorized_pfp_admin(conn, db, uid):
        await update.effective_message.reply_text(
            "⛔ Anda tidak memiliki izin untuk menjalankan perintah ini. "
            "Hanya Owner atau Admin yang dapat mengeksekusi posting manual.",
            parse_mode="HTML",
        )
        return

    status_msg = None
    try:
        status_msg = await update.effective_message.reply_text(
            "⏳ <i>Memeriksa pesan di channel penyimpanan (KEEP) dan memproses forward ke @DhruvaPoster...</i>",
            parse_mode="HTML",
        )
    except Exception as e:
        log.warning("Gagal kirim pesan status awal /post_keep: %s", e)

    from bot.jobs import execute_keep_to_post
    forwarded_count, err = await execute_keep_to_post(context.bot, db, conn, is_manual=True, triggered_by=uid)
    text = _format_manual_post_result(forwarded_count, err)

    if status_msg:
        try:
            await status_msg.edit_text(text, parse_mode="HTML")
        except Exception:
            await update.effective_message.reply_text(text, parse_mode="HTML")
    else:
        await update.effective_message.reply_text(text, parse_mode="HTML")


async def resolve_pfp_credit_user_id(
    conn, db: Database | None, actor_uid: int
) -> tuple[int, bool]:
    """
    Menentukan pemilik kredit /pfp (Agra & pfp_logs).
    Jika actor_uid terdaftar sebagai Akun Kerja di `linked_accounts`, kembalikan (main_user_id, True).
    Jika tidak (atau tabel/akun utama tidak tersedia), kembalikan (actor_uid, False).
    """
    if not conn or not db or not hasattr(db, "get_main_account_by_linked"):
        return actor_uid, False
    try:
        res_main = db.get_main_account_by_linked(conn, actor_uid)
        if not inspect.isawaitable(res_main):
            return actor_uid, False
        main_uid = await res_main
        if not isinstance(main_uid, int) or isinstance(main_uid, bool) or main_uid == actor_uid:
            return actor_uid, False

        # Pastikan Akun Utama benar-benar ada di tabel users agar insert agra_ledger tidak gagal FK
        if hasattr(db, "get_user"):
            res_user = db.get_user(conn, main_uid)
            if inspect.isawaitable(res_user):
                main_row = await res_user
                if not main_row:
                    log.warning(
                        "Akun utama %s untuk akun kerja %s tidak ditemukan di tabel users; fallback ke actor_uid",
                        main_uid,
                        actor_uid,
                    )
                    return actor_uid, False

        # Cegah rantai/siklus bila ada data historis bermasalah
        if hasattr(db, "get_linked_accounts"):
            res_own = db.get_linked_accounts(conn, actor_uid)
            if inspect.isawaitable(res_own):
                own_linked = await res_own
                if isinstance(own_linked, list) and len(own_linked) > 0:
                    log.warning(
                        "Konflik linked_accounts: akun %s memiliki akun kerja sendiri namun juga tertaut ke %s",
                        actor_uid,
                        main_uid,
                    )
                    return actor_uid, False

        return int(main_uid), True
    except Exception as e:
        log.debug("Melewati resolusi akun kerja untuk user %s: %s", actor_uid, e)
        return actor_uid, False


async def cmd_pfp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Handler utama perintah /pfp."""
    if not update.effective_message or not update.effective_user:
        return

    uid = update.effective_user.id
    conn = _conn(context)
    db = _db(context)

    action, data = parse_pfp_args(context.args or [])

    # Sub-perintah: Manual Post (POST)
    if action == "POST":
        await cmd_post_keep(update, context)
        return

    # Sub-perintah: Daily
    if action == "DAILY":
        if not is_owner(uid):
            await update.effective_message.reply_text(
                "⛔ Perintah ini hanya dapat diakses oleh Owner.",
                parse_mode="HTML",
            )
            return
        text, kb = await get_pfp_daily_content(conn, db)
        await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb)
        return

    # Sub-perintah: Weekly
    if action == "WEEKLY":
        if not is_owner(uid):
            await update.effective_message.reply_text(
                "⛔ Perintah ini hanya dapat diakses oleh Owner.",
                parse_mode="HTML",
            )
            return
        text, kb = await get_pfp_weekly_content(conn, db)
        await update.effective_message.reply_text(text, parse_mode="HTML", reply_markup=kb)
        return

    # Tanpa argumen: panduan (tidak diubah) + rekap post. Teks khusus owner di paling bawah.
    if action == "TUTOR":
        text, kb = await build_pfp_guide_message(conn, db, uid)
        await update.effective_message.reply_text(
            text,
            parse_mode="HTML",
            reply_markup=kb,
            disable_web_page_preview=True,
        )
        return

    # Validasi tautan
    if action == "SINGLE":
        parsed = parse_telegram_post_link(data)
        if not parsed:
            await update.effective_message.reply_text(
                "❌ <b>Format tautan tidak valid!</b>\n"
                "Pastikan tautan mengarah ke postingan channel Telegram.\n\n"
                "<i>Contoh:</i> <code>/pfp https://t.me/channel/123</code>",
                parse_mode="HTML",
            )
            return
        channel_id, msg_id = parsed
        start_id = end_id = msg_id
        total_requested = 1

    elif action == "RANGE":
        link1, link2 = data
        parsed1 = parse_telegram_post_link(link1)
        parsed2 = parse_telegram_post_link(link2)

        if not parsed1 or not parsed2:
            await update.effective_message.reply_text(
                "❌ <b>Format tautan rentang tidak valid!</b>\n"
                "Pastikan kedua tautan mengarah ke postingan channel Telegram.\n\n"
                "<i>Contoh:</i> <code>/pfp https://t.me/channel/100 to https://t.me/channel/120</code>",
                parse_mode="HTML",
            )
            return

        if parsed1[0] != parsed2[0]:
            await update.effective_message.reply_text(
                "❌ <b>Kedua tautan harus berasal dari channel yang sama!</b>",
                parse_mode="HTML",
            )
            return

        channel_id = parsed1[0]
        start_id = min(parsed1[1], parsed2[1])
        end_id = max(parsed1[1], parsed2[1])
        total_requested = end_id - start_id + 1
    else:
        await update.effective_message.reply_text(
            "❌ Format perintah tidak dikenali.\nKetik <code>/pfp</code> untuk melihat panduan.",
            parse_mode="HTML",
        )
        return

    if not KEEP_CH_ID:
        await update.effective_message.reply_text(
            "❌ Channel penyimpanan (<code>KEEP_CH_ID</code>) belum dikonfigurasi di bot.",
            parse_mode="HTML",
        )
        return

    # Cegah self-loop forwarding dari KEEP_CH_ID maupun POST_CH_ID (@DhruvaPoster)
    if (
        channel_id == KEEP_CH_ID
        or (POST_CH_ID and channel_id == POST_CH_ID)
        or str(channel_id).lower() == "@dhruvaposter"
    ):
        await update.effective_message.reply_text(
            "⛔ Tautan dari channel penyimpanan (KEEP) atau channel poster (<b>@DhruvaPoster</b>) tidak dapat di-forward ulang via <code>/pfp</code>.",
            parse_mode="HTML",
        )
        return

    credit_uid, is_work_account = await resolve_pfp_credit_user_id(conn, db, uid)

    user_locks = _pfp_user_locks()
    u_lock = user_locks.get(credit_uid)
    if u_lock is None:
        u_lock = asyncio.Lock()
        user_locks[credit_uid] = u_lock
    if u_lock.locked():
        busy_msg = (
            "⏳ Permintaan <code>/pfp</code> Anda (atau akun tertaut Anda) sebelumnya masih diproses. Mohon tunggu sebentar."
            if is_work_account
            else "⏳ Permintaan <code>/pfp</code> Anda sebelumnya masih diproses. Mohon tunggu sebentar."
        )
        await update.effective_message.reply_text(busy_msg, parse_mode="HTML")
        return

    async with u_lock:
        # Cegah duplikasi forward tautan/rentang identik oleh user (atau akun tertautnya) dalam kloter berjalan
        if conn and db and hasattr(conn, "execute"):
            try:
                since_ts = 0.0
                if hasattr(db, "get_setting"):
                    raw_ts = await db.get_setting(conn, "keep_last_report_ts", "0")
                    if isinstance(raw_ts, (int, float, str)):
                        try:
                            since_ts = float(raw_ts)
                        except (TypeError, ValueError):
                            since_ts = 0.0
                if since_ts <= 0:
                    today_wib = get_today_wib()
                    since_ts = datetime.combine(today_wib, datetime.min.time(), tzinfo=TZ).timestamp()
                if is_work_account:
                    dup_cur = await conn.execute(
                        """
                        SELECT id FROM pfp_logs
                        WHERE user_id IN (?, ?) AND created_at > ? AND channel_id = ?
                          AND (
                            (first_msg_id = ? AND last_msg_id = ?)
                            OR (first_msg_id <= ? AND last_msg_id >= ? AND forwarded_count >= (last_msg_id - first_msg_id + 1))
                          )
                        LIMIT 1
                        """,
                        (credit_uid, uid, since_ts, str(channel_id), start_id, end_id, start_id, end_id),
                    )
                else:
                    dup_cur = await conn.execute(
                        """
                        SELECT id FROM pfp_logs
                        WHERE user_id = ? AND created_at > ? AND channel_id = ?
                          AND (
                            (first_msg_id = ? AND last_msg_id = ?)
                            OR (first_msg_id <= ? AND last_msg_id >= ? AND forwarded_count >= (last_msg_id - first_msg_id + 1))
                          )
                        LIMIT 1
                        """,
                        (credit_uid, since_ts, str(channel_id), start_id, end_id, start_id, end_id),
                    )
                if await dup_cur.fetchone():
                    dup_msg = (
                        "⚠️ Tautan/rentang postingan tersebut sudah pernah Anda forward melalui Akun Utama atau Akun Kerja pada kloter berjalan."
                        if is_work_account
                        else "⚠️ Tautan/rentang postingan tersebut sudah pernah Anda forward pada kloter berjalan."
                    )
                    await update.effective_message.reply_text(dup_msg, parse_mode="HTML")
                    return
            except Exception as dup_e:
                log.debug("Melewati cek duplikasi pfp_logs: %s", dup_e)

        target_message_ids: list[int] | None = None
        expected_post_count = total_requested
        status_msg = None

        if total_requested > 100:
            try:
                status_msg = await update.effective_message.reply_text(
                    f"⏳ <i>Rentang ID berjarak {total_requested} (&gt; 100), memeriksa post aktif di channel…</i>",
                    parse_mode="HTML",
                )
            except Exception as e:
                log.warning("Gagal mengirim pesan status awal /pfp: %s", e)

            scanned_ids, exceeded, scan_err = await _scan_range_via_userbot_ipc(
                conn, db, channel_id, start_id, end_id
            )
            if scan_err:
                fail_scan = (
                    f"❌ Rentang ID berjarak <b>{total_requested}</b> (&gt; 100) dan gagal memindai post aktif "
                    f"via userbot (<code>{html.escape(scan_err)}</code>).\n"
                    "Pastikan channel bersifat publik atau dapat diakses userbot, atau bagi perintah menjadi rentang ID ≤ 100."
                )
                if status_msg:
                    try:
                        await status_msg.edit_text(fail_scan, parse_mode="HTML")
                    except Exception:
                        await update.effective_message.reply_text(fail_scan, parse_mode="HTML")
                else:
                    await update.effective_message.reply_text(fail_scan, parse_mode="HTML")
                return

            if exceeded or len(scanned_ids) > 100:
                exceed_msg = (
                    "❌ Rentang forward maksimal adalah <b>100 post</b> sekaligus.\n"
                    "Ditemukan lebih dari <b>100 post aktif</b> dalam rentang tersebut."
                )
                if status_msg:
                    try:
                        await status_msg.edit_text(exceed_msg, parse_mode="HTML")
                    except Exception:
                        await update.effective_message.reply_text(exceed_msg, parse_mode="HTML")
                else:
                    await update.effective_message.reply_text(exceed_msg, parse_mode="HTML")
                return

            if not scanned_ids:
                empty_msg = "ℹ️ Tidak ditemukan postingan aktif pada rentang tautan tersebut."
                if status_msg:
                    try:
                        await status_msg.edit_text(empty_msg, parse_mode="HTML")
                    except Exception:
                        await update.effective_message.reply_text(empty_msg, parse_mode="HTML")
                else:
                    await update.effective_message.reply_text(empty_msg, parse_mode="HTML")
                return

            target_message_ids = scanned_ids
            expected_post_count = len(scanned_ids)
            if status_msg:
                try:
                    await status_msg.edit_text(
                        f"⏳ <i>Ditemukan {expected_post_count} post aktif. Sedang mem-forward ke channel penyimpanan...</i>",
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
        else:
            try:
                status_msg = await update.effective_message.reply_text(
                    f"⏳ <i>Sedang mem-forward {total_requested} pesan ke channel penyimpanan...</i>",
                    parse_mode="HTML",
                )
            except Exception as e:
                log.warning("Gagal mengirim pesan status awal /pfp: %s", e)

        if target_message_ids is not None:
            forwarded_count, err = await forward_posts_to_keep(
                context.bot,
                conn,
                db,
                KEEP_CH_ID,
                channel_id,
                start_id,
                end_id,
                message_ids=target_message_ids,
            )
        else:
            forwarded_count, err = await forward_posts_to_keep(
                context.bot,
                conn,
                db,
                KEEP_CH_ID,
                channel_id,
                start_id,
                end_id,
            )

        if forwarded_count > 0:
            agra_added = False
            if conn and db:
                chat_id = update.effective_chat.id if update.effective_chat else uid
                try:
                    await db.log_pfp_forward(
                        conn=conn,
                        user_id=credit_uid,
                        chat_id=chat_id,
                        channel_id=str(channel_id),
                        first_msg_id=start_id,
                        last_msg_id=end_id,
                        forwarded_count=forwarded_count,
                        created_at=time.time(),
                    )
                except Exception as le:
                    log.warning("Gagal menyimpan pfp_logs user %s (actor %s): %s", credit_uid, uid, le)

                # Reward: 1 post = 1 Agra (tanpa batas), masuk ke Akun Utama jika via Akun Kerja
                try:
                    agra_desc = (
                        f"Reward forward {forwarded_count} post (/pfp via Akun Kerja {uid})"
                        if is_work_account
                        else f"Reward forward {forwarded_count} post (/pfp)"
                    )
                    await db.add_agra(
                        conn=conn,
                        target_id=credit_uid,
                        actor_id=uid,
                        amount=forwarded_count,
                        description=agra_desc,
                        chat_id=chat_id,
                        message_id=None,
                    )
                    agra_added = True
                except Exception as e:
                    log.warning("Gagal menambahkan Agra untuk pfp forward user %s (actor %s): %s", credit_uid, uid, e)

            is_private_chat = bool(
                update.effective_chat and getattr(update.effective_chat, "type", None) == "private"
            )
            if agra_added:
                if is_work_account:
                    target_lbl = f"Akun Utama (<code>{credit_uid}</code>)" if is_private_chat else "Akun Utama tertaut"
                    agra_note = f" (<b>+{forwarded_count} Agra</b> masuk ke {target_lbl})"
                else:
                    agra_note = f" (<b>+{forwarded_count if total_requested > 1 else 1} Agra</b>)"
            else:
                if is_work_account:
                    agra_note = "\n<i>⚠️ Catatan: Poin Agra gagal dicatat (pastikan Akun Utama sudah /start bot).</i>"
                else:
                    agra_note = "\n<i>⚠️ Catatan: Poin Agra gagal dicatat (pastikan akun sudah /start bot).</i>"
            if expected_post_count == 1 and total_requested == 1:
                reply_text = f"✅ <b>1 post</b> berhasil diforward ke channel penyimpanan.{agra_note}"
            else:
                reply_text = (
                    f"✅ Berhasil mem-forward <b>{forwarded_count}</b> dari <b>{expected_post_count}</b> "
                    f"post ke channel penyimpanan.{agra_note}"
                )
            if status_msg:
                try:
                    await status_msg.edit_text(reply_text, parse_mode="HTML")
                except Exception:
                    await update.effective_message.reply_text(reply_text, parse_mode="HTML")
            else:
                await update.effective_message.reply_text(reply_text, parse_mode="HTML")
        else:
            err_detail = f"\n<i>Detail: {html.escape(str(err))}</i>" if err else ""
            fail_text = (
                "❌ <b>Gagal mem-forward post.</b>\n"
                "Pastikan channel sumber bersifat publik atau bot memiliki izin akses, "
                f"dan konten tidak dibatasi dari forwarding.{err_detail}"
            )
            if status_msg:
                try:
                    await status_msg.edit_text(fail_text, parse_mode="HTML")
                except Exception:
                    await update.effective_message.reply_text(fail_text, parse_mode="HTML")
            else:
                await update.effective_message.reply_text(fail_text, parse_mode="HTML")


async def cb_pfp(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """CallbackQueryHandler untuk menu interaktif /pfp."""
    query = update.callback_query
    if not query or not update.effective_user:
        return

    uid = update.effective_user.id
    conn = _conn(context)
    db = _db(context)
    data = query.data or ""

    if data == "pfp:post":
        if not await is_authorized_pfp_admin(conn, db, uid):
            await query.answer("⛔ Hanya Owner atau Admin yang dapat mengakses menu ini.", show_alert=True)
            return
    elif not is_owner(uid):
        await query.answer("⛔ Hanya owner yang dapat mengakses menu ini.", show_alert=True)
        return

    answered = False
    try:
        if data == "pfp:post":
            await query.answer("⏳ Memproses forward manual...", show_alert=False)
            answered = True
            status_msg = None
            try:
                status_msg = await query.message.reply_text(
                    "⏳ <i>Memproses posting manual dari KEEP ke @DhruvaPoster...</i>",
                    parse_mode="HTML",
                )
            except Exception:
                pass

            from bot.jobs import execute_keep_to_post
            forwarded_count, err = await execute_keep_to_post(context.bot, db, conn, is_manual=True, triggered_by=uid)
            text = _format_manual_post_result(forwarded_count, err)

            if status_msg:
                try:
                    await status_msg.edit_text(text, parse_mode="HTML")
                except Exception:
                    await query.message.reply_text(text, parse_mode="HTML")
            else:
                await query.message.reply_text(text, parse_mode="HTML")

        elif data == "pfp:daily":
            text, kb = await get_pfp_daily_content(conn, db)
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
        elif data == "pfp:weekly":
            text, kb = await get_pfp_weekly_content(conn, db)
            await query.edit_message_text(text, parse_mode="HTML", reply_markup=kb)
        elif data == "pfp:menu":
            text, kb = await build_pfp_guide_message(conn, db, uid)
            await query.edit_message_text(
                text,
                parse_mode="HTML",
                reply_markup=kb,
                disable_web_page_preview=True,
            )
    except BadRequest as e:
        if "Message is not modified" not in str(e):
            log.warning("Gagal edit message %s: %s", data, e)
    except Exception as e:
        log.warning("Error in cb_pfp %s: %s", data, e)
    finally:
        if not answered:
            try:
                await query.answer()
            except Exception:
                pass
