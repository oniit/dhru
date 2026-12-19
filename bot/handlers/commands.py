from __future__ import annotations

import asyncio
from collections import OrderedDict
import html
import json
import logging
import unicodedata

log = logging.getLogger(__name__)
logger = log
from typing import TYPE_CHECKING

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import Forbidden, BadRequest
from telegram.ext import ContextTypes

import random
import string
import time

from bot.agra_parse import parse_add_command
from bot.setrole_parse import parse_setrole_command
from bot.database import (
    ROLE_ADMIN,
    ROLE_INTERNAL,
    ROLE_OWNER,
    ROLE_STUDENT,
    ROLE_BEM,
    ROLE_PURNA,
    ROLE_MABA,
    ROLE_CHARYARTHI,
    ROLE_PUBLIC,
)
from bot.settings import (
    CHOICES,
    ADMIN_IDS,
    OWNER_ID,
    BACKUP_CH_ID,
    PROFILE_FIELDS,
    choice_label,
    field_applies_to_role,
    filtered_choice_items,
    is_choice_allowed_for_profile,
    is_owner,
    is_admin_elevated,
    CHARYARTHI_GFORM_LINK,
    CHARYARTHI_OPREC_OPEN,
    PETINGGI_GID,
    PENDAFTAR_CH_ID,
    MABA_GROUP_LINK,
    MABA_CH_IDS,
    MABA_GROUP_GIDS,
    MABA_GROUP_NAMES,
    KELOMPOK_GID,
    SDM_CH_ID,
    SDM_GID,
    SDM_GROUP_ID,
    get_charyarthi_divisions,
    get_division_label,
    resolve_division_id,
    canonical_choice_id,
    profile_has_capability,
    resolve_highest_position_id,
)
from bot.timefmt import format_local_time, days_until_next_birthday

from .common import (
    field_label_for_key,
    fields_for_role,
    format_profile_card,
    keyboard_for_choices,
    keyboard_for_multi_choices,
    missing_required_fields,
    moderator_chat_ids,
    optional_fields_still_open,
    profile_from_row,
    normalize_multi_choice_value,
    role_display,
    sync_roles_from_env,
    user_row,
    is_dekan_profile,
    can_daftar_as_dean,
    user_in_dean_faculty_scope,
    dean_faculty_id,
    can_daftar_as_lecturer,
    lecturer_class_ids,
    user_in_lecturer_scope,
    student_enrolled_class_ids,
    can_manage_agra,
    can_assign_roles,
    can_approve_profile,
    can_view_sensitive_logs,
    can_report,
    can_tag_all,
    is_charyarthi_oprec_open,
    get_active_charyarthi_divisions,
    resolve_target_user,
    send_message_or_media_to_target,
    build_maba_verification_text,
    render_charyarthi_quiz_view,
    render_charyarthi_quiz_preview_page,
    get_user_jabatans,
    presence_allowed_class_ids,
    render_greeting_message,
    sanitize_telegram_html,
    validate_greeting_html,
    extract_greeting_source_from_message,
    HTML_TAG_PATTERN,
)

MULTI_UD_KEY = "multi_select"
ADMIN_TARGET_KEY = "admin_profile_target"
LENGKAPI_DONE_KEY = "__lengkapi_done"

ORRESET_SCOPE_KEY = "owner_reset_scope"


def _multi_clear(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(MULTI_UD_KEY, None)


def _multi_init(
    context: ContextTypes.DEFAULT_TYPE,
    field_key: str,
    flow: str,
    profile: dict,
) -> None:
    ids = normalize_multi_choice_value(profile.get(field_key))
    context.user_data[MULTI_UD_KEY] = {
        "field": field_key,
        "ids": set(ids),
        "flow": flow,
    }

if TYPE_CHECKING:
    import aiosqlite
    from telegram import Chat

    from bot.database import Database

log = logging.getLogger(__name__)


def _conn(context: ContextTypes.DEFAULT_TYPE):
    return context.application.bot_data["conn"]


def _db(context: ContextTypes.DEFAULT_TYPE):
    return context.application.bot_data["db"]


def _is_lengkapi_done(profile: dict) -> bool:
    return bool(profile.get(LENGKAPI_DONE_KEY))


def _display_name_from_row(row) -> str:
    if not row:
        return "—"
    profile = profile_from_row(row)
    return (
        profile.get("full_name")
        or f"{row['first_name'] or ''} {row['last_name'] or ''}".strip()
        or (f"@{row['username']}" if row["username"] else str(row["telegram_id"]))
    )


def _profile_request_status_text(
    original_text: str,
    *,
    status: str,
    decided_by_name: str,
) -> str:
    return f"{original_text}\n\nStatus: {status}.\nOleh: {decided_by_name}"


async def _broadcast_profile_request_status(
    context: ContextTypes.DEFAULT_TYPE,
    db,
    conn,
    request_id: int,
    *,
    status: str,
    decided_by_name: str,
    fallback_base_text: str,
) -> bool:
    """Edit semua pesan moderasi untuk pengajuan ini. True jika ada pesan terdaftar."""
    req = await db.get_profile_request(conn, request_id)
    stored = None
    if req:
        stored = dict(req).get("moderator_prompt_text")
    base = (stored or "").strip() or fallback_base_text
    refs = await db.list_profile_request_mod_messages(conn, request_id)
    if not refs:
        return False
    final_text = _profile_request_status_text(
        base, status=status, decided_by_name=decided_by_name
    )
    for r in refs:
        cid = int(r["mod_chat_id"])
        mid = int(r["message_id"])
        try:
            await context.bot.edit_message_text(
                chat_id=cid,
                message_id=mid,
                text=final_text,
                reply_markup=None,
            )
        except Exception as e:
            log.warning("profile req broadcast %s/%s: %s", cid, mid, e)
    return True


async def _mark_lengkapi_done_if_complete(conn, db, telegram_id: int) -> None:
    row = await user_row(conn, db, telegram_id)
    if not row:
        return
    profile = profile_from_row(row)
    if _is_lengkapi_done(profile):
        return
    if not missing_required_fields(profile, row["role"]):
        await db.set_profile_partial(conn, telegram_id, {LENGKAPI_DONE_KEY: True})


async def _revalidate_filtered_choice_fields(
    conn, db, telegram_id: int
) -> None:
    """Hapus nilai choice yang tidak lagi valid (mis. jurusan salah fakultas)."""
    row = await user_row(conn, db, telegram_id)
    if not row:
        return
    prof = profile_from_row(row)
    to_remove: list[str] = []
    role = row["role"]
    for f in PROFILE_FIELDS:
        if not field_applies_to_role(f, role, prof):
            if f.key == "bem_position" and role == ROLE_STUDENT:
                continue
            if f.key == "faculty" and role in (ROLE_STUDENT, ROLE_BEM, ROLE_MABA):
                continue
            if f.key in ("birth_date", "muse", "join_reason", "charyarthi_reason", "student_id"):
                continue
            if f.key in prof:
                to_remove.append(f.key)
        else:
            if f.type == "choice" and f.filter_by_field:
                val = prof.get(f.key)
                if val is not None and val != "":
                    if not is_choice_allowed_for_profile(f, prof, str(val)):
                        to_remove.append(f.key)
    if to_remove:
        await db.remove_profile_keys(conn, telegram_id, to_remove)
    if not is_dekan_profile(prof) and (prof.get("staff_faculty") or "").strip():
        await db.remove_profile_keys(conn, telegram_id, ["staff_faculty"])


async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    u = update.effective_user
    conn = _conn(context)
    db = _db(context)
    await sync_roles_from_env(db, conn)

    raw = {
        "id": u.id,
        "is_bot": u.is_bot,
        "first_name": u.first_name,
        "last_name": u.last_name,
        "username": u.username,
        "language_code": u.language_code,
        "is_premium": getattr(u, "is_premium", None),
        "added_to_attachment_menu": getattr(u, "added_to_attachment_menu", None),
        "can_connect_to_business": getattr(u, "can_connect_to_business", None),
        "allows_write_to_pm": getattr(u, "allows_write_to_pm", None),
    }
    await db.upsert_user_from_telegram(
        conn,
        telegram_id=u.id,
        username=u.username,
        first_name=u.first_name,
        last_name=u.last_name,
        language_code=u.language_code,
        is_premium=bool(getattr(u, "is_premium", False)),
        is_bot=u.is_bot,
        raw_profile={k: v for k, v in raw.items() if v is not None},
    )
    await db.set_onboarding_step(conn, u.id, None)
    await _revalidate_filtered_choice_fields(conn, db, u.id)
    row = await user_row(conn, db, u.id)
    profile = profile_from_row(row)
    role = row["role"] if row else ROLE_PUBLIC
    
    parts = (update.message.text or "").split()
    if len(parts) > 1 and parts[1].startswith("rempah_"):
        chat_id_str = parts[1][7:]
        await db.set_onboarding_step(conn, u.id, f"REMPAH_SETOR:{chat_id_str}")
        await update.message.reply_text("Silakan ketikkan angka nominal setoran rempah Anda (0-10):")
        return
        
    if role == ROLE_CHARYARTHI:
        p1 = profile.get("target_division_1")
        p2 = profile.get("target_division_2")
        p3 = profile.get("target_division_3")
        p1_label = get_division_label(p1) if p1 else "—"
        p2_label = get_division_label(p2) if p2 else None
        p3_label = get_division_label(p3) if p3 else None

        div_parts = [p1_label]
        if p2_label and p2 != p1:
            div_parts.append(p2_label)
        if p3_label and p3 not in (p1, p2):
            div_parts.append(p3_label)
        div_str = " / ".join(div_parts)

        status_text = (
            "🏛 <b>Status Pendaftaran Chāryārthī (Calon Staf)</b>\n\n"
            f"👤 <b>Nama:</b> {html.escape(profile.get('full_name') or u.first_name or '—')}\n"
            f"🏛 <b>Divisi Pilihan:</b> {div_str}\n"
            "📋 <b>Status:</b> ⏳ <i>Menunggu Peninjauan / Pengumuman</i>\n\n"
            "Berkas pendaftaran dan kelengkapan Anda telah diterima. Tim Seleksi sedang meninjau formulir pendaftaran. "
            "Hasil kelulusan akan diumumkan langsung melalui bot ini. Harap bersabar!"
        )
        await update.message.reply_text(status_text, parse_mode="HTML")
        return

    if role == ROLE_PUBLIC:
        buttons = []
        is_open = await is_charyarthi_oprec_open(db, conn)
        if is_open:
            active_divs = await get_active_charyarthi_divisions(db, conn)
            if active_divs:
                buttons.append([InlineKeyboardButton("📝 Pendaftaran Charya (Staf)", callback_data="charyarthi:start")])
            
        buttons.extend([
            [InlineKeyboardButton("👤 Daftar Akun Publik", callback_data="openlt:full_name")],
            [InlineKeyboardButton("📦 Pakai Kode Akademik", callback_data="pub:kode")],
            [InlineKeyboardButton("📞 Hubungi Instansi", callback_data="pub:hubungi")],
            [InlineKeyboardButton("💬 Pertanyaan Lainnya", callback_data="pub:lainnya")]
        ])
        keyboard = InlineKeyboardMarkup(buttons)
        await update.message.reply_text("Selamat datang! Silakan pilih menu berikut:", reply_markup=keyboard)
        return

    miss = missing_required_fields(profile, role)

    lines = [
        "Halo! Profil Telegram kamu sudah dicatat.",
        "",
        "Gunakan /lengkapi untuk melengkapi data bertahap, "
        "/ubah untuk mengajukan perubahan (perlu persetujuan admin), "
        "dan /profile untuk melihat profil.",
        "",
        "Perintah lain: /help",
    ]
    if miss:
        lines.append("")
        lines.append(f"📋 Masih kurang {len(miss)} data wajib — ketik /lengkapi.")

    await update.message.reply_text("\n".join(lines))

async def cmd_ospek_mode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    conn = _conn(context)
    db = _db(context)
    uid = update.effective_user.id
    row = await user_row(conn, db, uid)
    if not (is_owner(uid) or (row and row.get("role") == ROLE_OWNER)):
        await update.message.reply_text("Perintah ini hanya dapat dijalankan oleh Founder / Owner.")
        return

    parts = (update.message.text or "").split(maxsplit=1)
    if len(parts) < 2 or parts[1].lower() not in ("on", "off"):
        current = await db.get_setting(conn, "ospek_mode", "off")
        await update.message.reply_text(f"Penggunaan: /ospek_mode [on|off]\nStatus saat ini: {current.upper()}")
        return

    mode = parts[1].lower()
    await db.set_setting(conn, "ospek_mode", mode)
    await update.message.reply_text(f"Ospek mode disetel ke: {mode.upper()}")


async def cmd_maba(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Command untuk mendaftar sebagai Mahasiswa Baru (terutama bagi user publik lama)."""
    u = update.effective_user
    if not u or not update.message:
        return
    if update.effective_chat and update.effective_chat.type != "private":
        await update.message.reply_text("Silakan gunakan perintah ini di chat pribadi bot.")
        return
    conn = _conn(context)
    db = _db(context)
    
    row = await user_row(conn, db, u.id)
    if not row:
        await update.message.reply_text("Silakan ketik /start terlebih dahulu.")
        return
    if row["role"] not in ("public", "maba", "owner"):
        await update.message.reply_text("Anda sudah memiliki role lain dan tidak dapat mendaftar sebagai mahasiswa baru.")
        return
        
    await db.set_onboarding_step(conn, u.id, "MABA_NAME")
    await update.message.reply_text(
        "Ketikkan Nama Lengkap Anda:"
    )


async def cmd_charyarthi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Command untuk memulai formulir pendaftaran Charyarthi (calon staf)."""
    if not update.effective_user or not update.message:
        return
    u = update.effective_user
    conn = _conn(context)
    db = _db(context)

    is_open = await is_charyarthi_oprec_open(db, conn)
    active_divs = await get_active_charyarthi_divisions(db, conn)
    if not is_open or not active_divs:
        await update.message.reply_text("Pendaftaran Charya saat ini sedang ditutup atau belum ada divisi yang dibuka.")
        return

    user_r = await user_row(conn, db, u.id)
    if user_r:
        if user_r["role"] == ROLE_CHARYARTHI:
            await update.message.reply_text("Anda sudah terdaftar sebagai Chāryārthī (dalam antrean seleksi).")
            return
        if user_r["role"] in (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL):
            await update.message.reply_text("Anda sudah berstatus Charya / Petinggi.")
            return
        if user_r["role"] in (ROLE_STUDENT, ROLE_MABA, ROLE_BEM):
            await update.message.reply_text("Mahasiswa aktif belum dapat melamar menjadi staf. Anda harus menjadi alumni terlebih dahulu.")
            return

    prof = profile_from_row(user_r) if user_r else {}
    if prof.get("application_status") == "REJECTED":
        await db.set_profile_partial(conn, u.id, {"application_status": None})
        prof["application_status"] = None

    if prof.get("full_name"):
        await db.set_onboarding_step(conn, u.id, "CHARYARTHI_REASON")
        cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="charyarthi:cancel")]])
        await update.message.reply_text(
            f"Pendaftaran Chāryārthī (Calon Staf).\n\nNama Lengkap: <b>{html.escape(prof['full_name'])}</b> (Sudah terisi)\n\nSilakan ketikkan <b>Alasan Anda Mendaftar Menjadi Staf</b>:",
            parse_mode="HTML",
            reply_markup=cancel_kb
        )
        return

    await db.set_onboarding_step(conn, u.id, "CHARYARTHI_NAME")
    cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="charyarthi:cancel")]])
    await update.message.reply_text(
        "🏛 <b>Pendaftaran Chāryārthī (Calon Staf)</b>\n\n"
        "Selamat datang di formulir pendaftaran calon staf Dhruva.\n"
        "Silakan ketikkan <b>Nama Lengkap</b> Anda:",
        reply_markup=cancel_kb,
        parse_mode="HTML"
    )


async def cmd_kode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if update.effective_chat and update.effective_chat.type != "private":
        await update.message.reply_text("Silakan gunakan perintah ini di chat pribadi bot.")
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row:
        await update.message.reply_text("Silakan ketik /start terlebih dahulu.")
        return

    parts = (update.message.text or "").split(maxsplit=1)
    if len(parts) > 1 and parts[1].strip():
        from .messages import handle_input_code
        await handle_input_code(update, context, parts[1].strip())
        return

    await db.set_onboarding_step(conn, update.effective_user.id, "INPUT_CODE")
    await update.message.reply_text("Silakan ketikkan/tempel kode akses (huruf besar) yang Anda terima dari pihak akademik:")


async def cmd_gencode(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("Tidak diizinkan.")
        return

    conn = _conn(context)
    db = _db(context)

    parts = (update.message.text or "").split()
    args = context.args or (parts[1:] if len(parts) > 1 else [])

    if not args:
        # Tampilkan Sub Menu
        cur_std = await conn.execute("SELECT COUNT(*) as c FROM access_codes WHERE used_by IS NULL")
        row_std = await cur_std.fetchone()
        count_std = int(row_std["c"]) if row_std else 0

        cur_wkt = await conn.execute("SELECT COUNT(*) as c FROM warkat_codes WHERE used_by IS NULL")
        row_wkt = await cur_wkt.fetchone()
        count_wkt = int(row_wkt["c"]) if row_wkt else 0

        current_gen = int(await db.get_setting(conn, "current_generasi", "1"))

        keyboard = InlineKeyboardMarkup([
            [InlineKeyboardButton(f"📦 Kode Standar Tersedia ({count_std})", callback_data="gencode:avail_std")],
            [InlineKeyboardButton(f"📜 Warkat Kehormatan Tersedia ({count_wkt})", callback_data="gencode:avail_wkt")],
        ])

        menu_text = (
            "🎫 <b>Manajemen Kode Akses & Warkat Kehormatan</b>\n\n"
            f"<b>Status Stok Saat Ini (Generasi {current_gen}):</b>\n"
            f"• Kode Akses Standar Tersedia: <b>{count_std}</b> kode\n"
            f"• Warkat Kehormatan Tersedia: <b>{count_wkt}</b> warkat\n\n"
            "<b>Sub Menu / Perintah Terkait:</b>\n"
            "• <code>/gencode &lt;jumlah&gt; [role]</code> — Membuat kode akses registrasi baru (default: student).\n"
            "  <i>Contoh:</i> <code>/gencode 5 student</code> atau <code>/gencode 1 bem</code>\n"
            "• <code>/gencode_avail</code> — Melihat daftar kode akses standar yang belum diklaim.\n"
            "• <code>/gencode_warkat [jumlah]</code> (atau <code>/genwarkat</code>) — Membuat Warkat Kehormatan.\n"
            "  <i>Contoh:</i> <code>/gencode_warkat 3</code>\n"
            "• <code>/gencode_warkat_avail</code> (atau <code>/genwarkat_avail</code>) — Melihat daftar Warkat Kehormatan yang belum digunakan."
        )
        await update.message.reply_text(menu_text, reply_markup=keyboard, parse_mode="HTML")
        return

    count = 1
    target_role = "student"

    if args[0].isdigit():
        count = int(args[0])
        if len(args) > 1:
            target_role = args[1].lower()
    else:
        target_role = args[0].lower()

    if target_role not in (ROLE_ADMIN, ROLE_INTERNAL, ROLE_BEM, ROLE_STUDENT, ROLE_MABA, ROLE_CHARYARTHI):
        await update.message.reply_text("Role target tidak valid. Gunakan: admin, internal, bem, student, maba, atau charyarthi.")
        return

    if count > 100:
        count = 100
    if count < 1:
        count = 1

    codes = []
    now = time.time()
    for _ in range(count):
        codes.append((''.join(random.choices(string.ascii_uppercase + string.digits, k=10)), now, target_role))

    await conn.executemany("INSERT INTO access_codes (code, created_at, target_role) VALUES (?, ?, ?)", codes)
    await conn.commit()

    await update.message.reply_text(
        f"Berhasil generate {count} kode akses (Role: {target_role}):\n\n" + "\n".join(f"<code>{c[0]}</code>" for c in codes),
        parse_mode="HTML"
    )


async def cmd_gencode_avail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or row["role"] != ROLE_OWNER:
        await update.message.reply_text("Tidak diizinkan.")
        return
    
    cur = await conn.execute("SELECT code, target_role FROM access_codes WHERE used_by IS NULL ORDER BY created_at DESC")
    rows = await cur.fetchall()
    if not rows:
        await update.message.reply_text("Tidak ada kode akses yang tersedia (belum diklaim).")
        return
        
    lines = [f"Terdapat {len(rows)} kode akses yang belum diklaim:\n"]
    for r in rows:
        lines.append(f"<code>{r['code']}</code> (Role: {r['target_role']})")
    
    buf = []
    char_count = 0
    for l in lines:
        if char_count + len(l) + 1 > 3800:
            buf.append("\n...(terpotong karena terlalu panjang)")
            break
        buf.append(l)
        char_count += len(l) + 1
    await update.message.reply_text("\n".join(buf), parse_mode="HTML")


async def cmd_gencode_warkat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("Hanya owner yang berhak membuat Warkat Kehormatan.")
        return

    parts = (update.message.text or "").split()
    count = 1
    if len(parts) > 1 and parts[1].isdigit():
        count = int(parts[1])
    if count > 50:
        count = 50

    now = time.time()
    expires_charya = now + (60 * 86400)  # 60 hari untuk Jalur Charya
    current_gen = int(await db.get_setting(conn, "current_generasi", "1"))
    max_gen = current_gen + 1  # Berlaku 2 generasi: generasi berjalan saat rilis dan 1 generasi berikutnya

    import secrets
    codes_data = []
    for _ in range(count):
        token = secrets.token_hex(3).upper()
        code = f"WARKAT-{token[:3]}-{token[3:]}"
        codes_data.append((code, now, update.effective_user.id, expires_charya, current_gen, max_gen))

    await db.create_warkat_codes(conn, codes_data)

    charya_exp_str = format_local_time(expires_charya)
    lines = [
        f"📜 <b>Berhasil Membuat {count} Warkat Kehormatan</b>\n",
        f"• <b>Masa Berlaku Prakarsha (Staf):</b> 60 Hari (s/d {charya_exp_str})",
        f"• <b>Masa Berlaku Svatantra (Pravesa):</b> 2 Generasi (s/d Generasi {max_gen})\n",
        "<b>Daftar Kode Warkat:</b>",
    ]
    for item in codes_data:
        lines.append(f"• <code>{item[0]}</code>")

    lines.append("\n💡 <i>Penerima warkat dapat menukarkannya melalui perintah <code>/kode [KODE]</code> di chat bot.</i>")
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_gencode_warkat_avail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("Tidak diizinkan.")
        return

    rows = await db.get_available_warkat_codes(conn)
    if not rows:
        await update.message.reply_text("Tidak ada Warkat Kehormatan yang belum digunakan.")
        return

    current_gen = int(await db.get_setting(conn, "current_generasi", "1"))
    lines = [f"📜 <b>Terdapat {len(rows)} Warkat Kehormatan Belum Digunakan (Gen Saat Ini: {current_gen}):</b>\n"]
    now = time.time()
    for r in rows:
        charya_status = "✅ Aktif" if now <= r["expires_charya"] else "❌ Expired"
        pravesa_status = "✅ Aktif" if current_gen <= r["max_generasi"] else "❌ Expired"
        lines.append(
            f"• <code>{r['code']}</code> | Prakarsha: {charya_status} | Svatantra: {pravesa_status} (s/d Gen {r['max_generasi']})"
        )

    buf = []
    char_count = 0
    for l in lines:
        if char_count + len(l) + 1 > 3800:
            buf.append("\n...(terpotong karena terlalu panjang)")
            break
        buf.append(l)
        char_count += len(l) + 1
    await update.message.reply_text("\n".join(buf), parse_mode="HTML")


async def handle_warkat_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q:
        return
    await q.answer()
    data = q.data or ""
    parts = data.split(":")
    if len(parts) < 2:
        return

    action = parts[1]
    conn = _conn(context)
    db = _db(context)
    uid = q.from_user.id

    if action == "cancel":
        await db.set_onboarding_step(conn, uid, None)
        context.user_data.pop("warkat_flow", None)
        try:
            await q.edit_message_text("❌ Proses penukaran Warkat Kehormatan dibatalkan.")
        except Exception:
            pass
        return

    elif action == "pravesa":
        code = parts[2] if len(parts) > 2 else ""
        w = await db.get_warkat_code(conn, code)
        if not w or w.get("used_by"):
            await q.edit_message_text("❌ Warkat ini sudah tidak valid atau telah digunakan sebelumnya.")
            return

        cur_gen = int(await db.get_setting(conn, "current_generasi", "1"))
        if cur_gen > w["max_generasi"]:
            await q.edit_message_text(
                f"❌ Masa berlaku warkat untuk Jalur Svatantra (Bebas Pravesa) telah berakhir (maks. Generasi {w['max_generasi']}, saat ini Generasi {cur_gen})."
            )
            return

        redeemed = await db.redeem_warkat_code(conn, code, uid, chosen_track="pravesa")
        if not redeemed:
            await q.edit_message_text("❌ Gagal menukarkan warkat (mungkin sudah digunakan oleh pengguna lain).")
            return

        await db.set_role(conn, uid, ROLE_STUDENT)
        await db.set_onboarding_step(conn, uid, None)
        await db.set_profile_partial(conn, uid, {"warkat_code": code, "track": "pravesa"})

        await q.edit_message_text(
            "🎉 <b>Selamat! Penukaran Warkat Berhasil.</b>\n\n"
            "Anda telah resmi menjadi <b>Shishya (Mahasiswa)</b> Institut Dhruva Ekāgra melalui jalur <b>Svatantra (Bebas Pravesa)</b> tanpa perlu mengikuti kegiatan Ospek!\n\n"
            "Silakan ketik /lengkapi untuk memeriksa atau memperbarui profil data diri Anda.",
            parse_mode="HTML"
        )

        u = q.from_user
        username_str = f"@{u.username}" if u.username else "Tanpa Username"
        name_str = u.first_name + (f" {u.last_name}" if u.last_name else "")

        if OWNER_ID and str(OWNER_ID) != "0":
            try:
                await context.bot.send_message(
                    chat_id=OWNER_ID,
                    text=f"📜 <b>Warkat Kehormatan Digunakan (Jalur Svatantra)</b>\n"
                         f"<b>Oleh:</b> {html.escape(name_str)} ({username_str})\n"
                         f"<b>ID:</b> <code>{u.id}</code>\n"
                         f"<b>Kode:</b> <code>{code}</code>\n"
                         f"<b>Role Baru:</b> <code>student</code>",
                    parse_mode="HTML"
                )
            except Exception:
                pass

        if BACKUP_CH_ID:
            try:
                await context.bot.send_message(
                    chat_id=BACKUP_CH_ID,
                    text=f"📜 <b>Warkat Kehormatan Digunakan (Jalur Svatantra)</b>\n"
                         f"<b>Oleh:</b> {html.escape(name_str)} ({username_str})\n"
                         f"<b>Kode:</b> <code>{code}</code>",
                    parse_mode="HTML"
                )
            except Exception:
                pass
        return

    elif action == "charya":
        code = parts[2] if len(parts) > 2 else ""
        w = await db.get_warkat_code(conn, code)
        if not w or w.get("used_by"):
            await q.edit_message_text("❌ Warkat ini sudah tidak valid atau telah digunakan sebelumnya.")
            return

        now = time.time()
        if now > w["expires_charya"]:
            await q.edit_message_text("❌ Masa berlaku warkat untuk Jalur Prakarsha telah kedaluwarsa (maksimal 60 hari).")
            return

        context.user_data["warkat_flow"] = {"code": code, "d1": None, "d2": None, "d3": None, "r1": None, "r2": None, "r3": None}

        active_divs = await get_active_charyarthi_divisions(db, conn)
        if not active_divs:
            active_divs = get_charyarthi_divisions()

        buttons = []
        row_btn = []
        for did, dlbl in active_divs:
            row_btn.append(InlineKeyboardButton(dlbl, callback_data=f"warkat:cdiv1:{code}:{did}"))
            if len(row_btn) == 2:
                buttons.append(row_btn)
                row_btn = []
        if row_btn:
            buttons.append(row_btn)
        buttons.append([InlineKeyboardButton("❌ Batal", callback_data="warkat:cancel")])

        await q.edit_message_text(
            "🏛 <b>Jalur Prakarsha — Pilihan Divisi 1</b>\n\n"
            "Silakan pilih <b>Divisi Pilihan Pertama (1)</b> yang paling Anda minati:",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="HTML"
        )
        return

    elif action == "cdiv1":
        code = parts[2] if len(parts) > 2 else ""
        did1 = parts[3] if len(parts) > 3 else ""

        flow = context.user_data.get("warkat_flow") or {}
        flow["code"] = code
        flow["d1"] = did1
        context.user_data["warkat_flow"] = flow

        d1_lbl = get_division_label(did1)
        active_divs = await get_active_charyarthi_divisions(db, conn)
        if not active_divs:
            active_divs = get_charyarthi_divisions()

        buttons = []
        row_btn = []
        for did, dlbl in active_divs:
            if did == did1:
                continue
            row_btn.append(InlineKeyboardButton(dlbl, callback_data=f"warkat:cdiv2:{code}:{did}"))
            if len(row_btn) == 2:
                buttons.append(row_btn)
                row_btn = []
        if row_btn:
            buttons.append(row_btn)
        buttons.append([InlineKeyboardButton("❌ Batal", callback_data="warkat:cancel")])

        await q.edit_message_text(
            "🏛 <b>Jalur Prakarsha — Pilihan Divisi 2</b>\n\n"
            f"Pilihan 1: <b>{d1_lbl}</b>\n\n"
            "Silakan pilih <b>Divisi Pilihan Kedua (2)</b>:",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="HTML"
        )
        return

    elif action == "cdiv2":
        code = parts[2] if len(parts) > 2 else ""
        did2 = parts[3] if len(parts) > 3 else ""

        flow = context.user_data.get("warkat_flow") or {}
        flow["code"] = code
        flow["d2"] = did2
        context.user_data["warkat_flow"] = flow

        d1_id = flow.get("d1")
        d1_lbl = get_division_label(d1_id) if d1_id else "-"
        d2_lbl = get_division_label(did2)

        active_divs = await get_active_charyarthi_divisions(db, conn)
        if not active_divs:
            active_divs = get_charyarthi_divisions()

        buttons = []
        row_btn = []
        for did, dlbl in active_divs:
            if did in (d1_id, did2):
                continue
            row_btn.append(InlineKeyboardButton(dlbl, callback_data=f"warkat:cdiv3:{code}:{did}"))
            if len(row_btn) == 2:
                buttons.append(row_btn)
                row_btn = []
        if row_btn:
            buttons.append(row_btn)
        buttons.append([InlineKeyboardButton("❌ Batal", callback_data="warkat:cancel")])

        await q.edit_message_text(
            "🏛 <b>Jalur Prakarsha — Pilihan Divisi 3</b>\n\n"
            f"Pilihan 1: <b>{d1_lbl}</b>\n"
            f"Pilihan 2: <b>{d2_lbl}</b>\n\n"
            "Silakan pilih <b>Divisi Pilihan Ketiga (3)</b>:",
            reply_markup=InlineKeyboardMarkup(buttons),
            parse_mode="HTML"
        )
        return

    elif action == "cdiv3":
        code = parts[2] if len(parts) > 2 else ""
        did3 = parts[3] if len(parts) > 3 else ""

        flow = context.user_data.get("warkat_flow") or {}
        flow["code"] = code
        flow["d3"] = did3
        context.user_data["warkat_flow"] = flow

        d1_id = flow.get("d1")
        d2_id = flow.get("d2")
        d1_lbl = get_division_label(d1_id) if d1_id else "-"
        d2_lbl = get_division_label(d2_id) if d2_id else "-"
        d3_lbl = get_division_label(did3)

        await db.set_onboarding_step(conn, uid, f"WARKAT_REASON_1:{code}")

        cancel_kb = InlineKeyboardMarkup([
            [InlineKeyboardButton("❌ Batal", callback_data="warkat:cancel")]
        ])

        await q.edit_message_text(
            "🏛 <b>Jalur Prakarsha (Calon Staf) — Alasan Pemilihan Divisi</b>\n\n"
            "Divisi yang Anda pilih:\n"
            f"1. <b>{d1_lbl}</b>\n"
            f"2. <b>{d2_lbl}</b>\n"
            f"3. <b>{d3_lbl}</b>\n\n"
            f"Sebagai bahan pertimbangan penempatan divisi oleh tim SDM, silakan ketikkan <b>alasan Anda memilih Divisi 1 ({d1_lbl})</b>:",
            reply_markup=cancel_kb,
            parse_mode="HTML"
        )
        return

    elif action == "csubmit":
        code = parts[2] if len(parts) > 2 else ""
        w = await db.get_warkat_code(conn, code)
        if not w or w.get("used_by"):
            await q.edit_message_text("❌ Warkat ini sudah tidak valid atau telah digunakan sebelumnya.")
            return

        now = time.time()
        if now > w["expires_charya"]:
            await q.edit_message_text("❌ Masa berlaku warkat untuk Jalur Prakarsha telah kedaluwarsa.")
            return

        flow = context.user_data.get("warkat_flow") or {}
        d1_id = flow.get("d1")
        d2_id = flow.get("d2")
        d3_id = flow.get("d3")
        r1 = flow.get("r1") or "-"
        r2 = flow.get("r2") or "-"
        r3 = flow.get("r3") or "-"
        if not (d1_id and d2_id and d3_id):
            await q.edit_message_text("❌ Data pilihan divisi tidak lengkap. Silakan ulangi penukaran warkat dengan /kode.")
            return

        d1_lbl = get_division_label(d1_id)
        d2_lbl = get_division_label(d2_id)
        d3_lbl = get_division_label(d3_id)

        redeemed = await db.redeem_warkat_code(conn, code, uid, chosen_track="charya", div1=d1_id, div2=d2_id, div3=d3_id)
        if not redeemed:
            await q.edit_message_text("❌ Gagal menukarkan warkat (mungkin sudah digunakan oleh pengguna lain).")
            return

        await db.set_role(conn, uid, ROLE_CHARYARTHI)
        await db.set_profile_partial(conn, uid, {
            "target_division_1": d1_id,
            "target_division_2": d2_id,
            "target_division_3": d3_id,
            "reason_division_1": r1,
            "reason_division_2": r2,
            "reason_division_3": r3,
            "charyarthi_reason": f"Pilihan 1 ({d1_lbl}): {r1}\nPilihan 2 ({d2_lbl}): {r2}\nPilihan 3 ({d3_lbl}): {r3}",
            "application_status": "PENDING",
            "applied_at": time.time(),
            "warkat_code": code,
            "track": "prakarsha",
        })
        await db.set_onboarding_step(conn, uid, None)
        context.user_data.pop("warkat_flow", None)

        await q.edit_message_text(
            "✅ <b>Pendaftaran Jalur Prakarsha Berhasil Dikirim!</b>\n\n"
            "Warkat Kehormatan Anda telah berhasil digunakan. Data pilihan divisi & alasan Anda:\n"
            f"1. <b>{d1_lbl}</b>\n"
            f"   <i>Alasan:</i> {html.escape(r1)}\n\n"
            f"2. <b>{d2_lbl}</b>\n"
            f"   <i>Alasan:</i> {html.escape(r2)}\n\n"
            f"3. <b>{d3_lbl}</b>\n"
            f"   <i>Alasan:</i> {html.escape(r3)}\n\n"
            "Tim SDM dan Petinggi akan meninjau berkas CV yang Anda kirimkan ke <b>@HRDhruvaBot</b> beserta pertimbangan alasan di atas. "
            "Hasil kelulusan seleksi akan diumumkan langsung melalui bot ini. Terima kasih! ✨",
            parse_mode="HTML"
        )

        u_row = await user_row(conn, db, uid)
        prof = profile_from_row(u_row)
        first_name = u_row["first_name"] if u_row and u_row["first_name"] else "Tanpa Nama"
        nama = html.escape(str(prof.get("full_name") or first_name))
        uname = f"@{html.escape(u_row['username'])}" if u_row and u_row["username"] else "Tanpa Username"

        msg_admin = (
            "📑 <b>PENDAFTARAN CHARYA (JALUR PRAKARSHA)</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Nama:</b> <a href=\"tg://user?id={uid}\">{nama}</a>\n"
            f"🔗 <b>Username:</b> {uname}\n"
            f"🆔 <b>ID:</b> <code>{uid}</code>\n"
            f"📜 <b>Kode Warkat:</b> <code>{code}</code>\n"
            f"🏛 <b>Pilihan 1:</b> {d1_lbl}\n"
            f"   <i>Alasan:</i> {html.escape(r1)}\n\n"
            f"🏛 <b>Pilihan 2:</b> {d2_lbl}\n"
            f"   <i>Alasan:</i> {html.escape(r2)}\n\n"
            f"🏛 <b>Pilihan 3:</b> {d3_lbl}\n"
            f"   <i>Alasan:</i> {html.escape(r3)}\n\n"
            "📄 <b>Berkas CV:</b> Dikirim ke @HRDhruvaBot\n"
            "📢 <b>Catatan:</b> Bebas promo & bebas tes tertulis (Jalur Prakarsha)\n"
            f"⏱ <b>Waktu:</b> {format_local_time(time.time())}\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "<i>Silakan periksa CV di @HRDhruvaBot sebelum memutuskan:</i>"
        )

        admin_buttons = [
            [InlineKeyboardButton(f"✅ Terima Pilihan 1 ({d1_lbl})", callback_data=f"charyarthi:acc:{uid}:1")],
            [InlineKeyboardButton(f"✅ Terima Pilihan 2 ({d2_lbl})", callback_data=f"charyarthi:acc:{uid}:2")],
            [InlineKeyboardButton(f"✅ Terima Pilihan 3 ({d3_lbl})", callback_data=f"charyarthi:acc:{uid}:3")],
            [InlineKeyboardButton("❌ Tolak Lamaran", callback_data=f"charyarthi:rej:{uid}")],
        ]

        if PENDAFTAR_CH_ID:
            try:
                await context.bot.send_message(
                    chat_id=PENDAFTAR_CH_ID,
                    text=msg_admin,
                    reply_markup=InlineKeyboardMarkup(admin_buttons),
                    parse_mode="HTML"
                )
            except Exception as e:
                log.warning("Gagal mengirim info pendaftar charya warkat ke %s: %s", PENDAFTAR_CH_ID, e)

        sdm_target = SDM_CH_ID or SDM_GID
        if sdm_target:
            try:
                sdm_msg = (
                    "📜 <b>PENDAFTARAN JALUR KHUSUS WARKAT (TIM SDM)</b>\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    f"👤 <b>Pelamar:</b> <a href=\"tg://user?id={uid}\">{nama}</a> ({uname})\n"
                    f"🆔 <b>ID:</b> <code>{uid}</code>\n"
                    f"📜 <b>Kode Warkat:</b> <code>{code}</code>\n"
                    f"🏛 <b>Pilihan 1:</b> {d1_lbl}\n"
                    f"🏛 <b>Pilihan 2:</b> {d2_lbl}\n"
                    f"🏛 <b>Pilihan 3:</b> {d3_lbl}\n"
                    "📄 <b>Berkas CV:</b> Dikirim ke @HRDhruvaBot (Bebas tugas promo & bebas tes tertulis)\n"
                    f"⏱ <b>Waktu:</b> {format_local_time(time.time())}\n"
                    "━━━━━━━━━━━━━━━━━━"
                )
                await context.bot.send_message(
                    chat_id=sdm_target,
                    text=sdm_msg,
                    parse_mode="HTML"
                )
            except Exception as e:
                log.warning("Gagal mengirim info warkat charya ke SDM (%s): %s", sdm_target, e)
        return


def help_for_role(role: str, profile: dict | None = None) -> str:
    prof = profile if profile is not None else {}
    allowed_classes = presence_allowed_class_ids(role, prof)
    can_open_presensi = allowed_classes is None or len(allowed_classes) > 0

    lines = [
        "<b>Perintah umum</b>",
        "/start — Daftar & sinkron profil Telegram",
        "/profile — Profil akun & total Agra",
        "/lengkapi — Isi data wajib awal (sekali)",
        "/ubah — Ajukan perubahan (disetujui admin)",
        "/kode [kode] — Tukar Kode Akses / Warkat Kehormatan",
        "/pfp — Forward post channel ke KEEP channel (+1 Agra)",
        "/link_kerja / /cek_akun_kerja — Tautkan & cek Akun Kerja (LPM & PFP)",
        "",
    ]
    if role == ROLE_PUBLIC:
        lines.append(
            "<b>Pendaftaran & Publik</b>\n"
            "/charyarthi — Formulir pendaftaran calon staf (Chāryārthī)\n"
            "/maba — Pendaftaran Mahasiswa Baru\n"
        )
    if role in (ROLE_STUDENT, ROLE_BEM, ROLE_PURNA):
        ai_line = "/ai [pertanyaan] — Tanya jawab AI (/ai_reset untuk reset topik)\n" if role in (ROLE_STUDENT, ROLE_BEM) else ""
        lines.append(
            "<b>Shishya & Akademik</b>\n/hadir — Presensi ke sesi yang dibuka\n"
            "/tugas — Menu & Dashboard Tugas\n"
            "/kartu — Kartu Tanda Shishya (KTS)\n"
            "/foto — Ganti pas foto KTS\n"
            "/transkrip — Transkrip Nilai Akademik\n"
            "/ijazah — Ijazah Kelulusan Resmi\n"
            f"{ai_line}"
        )
    if role in (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL):
        staff_lines = [
            "<b>Staf / Pengajar</b>",
            "/tugas — Menu Buka/Kelola Tugas",
            "/kartu — Kartu Pegawai",
            "/foto — Ganti pas foto Pegawai",
            "/kontrak — Kontrak Kerja",
            "/ai [pertanyaan] — Tanya jawab AI (/ai_reset untuk reset topik)",
        ]
        lines.append("\n".join(staff_lines) + "\n")
    if role != ROLE_PUBLIC:
        lines.append(
            "<b>Komunitas & Agra</b>\n"
            "/transfer [@user] [nominal] — Transfer saldo Agra\n"
            "/leaderboard — Peringkat saldo Agra terbanyak\n"
            "/menfess — Kirim Menfess anonim\n"
            "/menfess_read — Baca Menfess masuk\n"
            "/manosraya — Salurkan aspirasi / curhat mahasiswa\n"
        )
    if can_report(role, prof) or can_open_presensi:
        lines.extend([
            "<b>Sistem Presensi</b>",
            "/presensi — Menu Utama Presensi",
            ""
        ])
    if can_report(role, prof) or can_daftar_as_dean(role, prof) or can_daftar_as_lecturer(role, prof):
        lines.extend(
            [
                "<b>Daftar Pengguna</b>",
                "/daftar — Menu Daftar Pengguna",
                ""
            ]
        )
    if can_tag_all(role, prof):
        lines.extend(
            [
                "<b>Mention Grup</b>",
                "/tagall — Menu Mention & Broadcast",
                ""
            ]
        )
    if can_manage_agra(role, prof):
        lines.extend(
            [
                "<b>Manajemen Agra</b>",
                "/agra — Menu Manajemen Agra",
                "",
            ]
        )

    if role in (ROLE_OWNER, ROLE_ADMIN):
        lines.extend([
            "<b>Auto-reply (Trigger)</b>",
            "/trigger — Menu Auto-reply",
            ""
        ])
    if can_view_sensitive_logs(role, prof):
        lines.extend(
            [
                "<b>Audit & Log</b>",
                "/log — Ringkasan & Menu Log",
                ""
            ]
        )
    if can_approve_profile(role, prof):
        lines.extend(
            [
                "<b>Admin</b>",
                "/pending — Antrean ubah profil",
                "<code>/admin_data [id/username]</code> — Ubah profil user",
                "<i>Atau balas pesan user lalu</i> <code>/admin_data</code>",
                "<code>/transkrip [nim/nama]</code> — Cetak Transkrip Shishya",
                "<code>/ijazah [nim/nama]</code> — Cetak Ijazah Shishya",
                "<code>/kick [@user|id]</code> — Keluarkan anggota dari grup",
                "<code>/setting_charyarthi</code> — Pengaturan pendaftaran calon staf",
                "<code>/post_keep</code> — Posting manual KEEP ke poster & bersihkan",
                "",
            ]
        )
    lines.append(" ")
    return "\n".join(lines)


async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    conn = _conn(context)
    db = _db(context)
    uid = update.effective_user.id
    row = await user_row(conn, db, uid)
    role = row["role"] if row else ROLE_STUDENT
    profile = profile_from_row(row) if row else {}

    # Jika pemanggil adalah Owner, samakan tampilan help dengan Admin
    display_role = ROLE_ADMIN if (role == ROLE_OWNER or is_owner(uid)) else role
    text = help_for_role(display_role, profile)

    if is_owner(uid):
        text += "💡 <i>Khusus Founder/Owner: Ketik <code>/help_owner</code> untuk melihat seluruh perintah wewenang Owner.</i>"

    await update.message.reply_text(text, parse_mode="HTML")


async def cmd_help_owner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Perintah khusus Founder/Owner untuk menampilkan semua wewenang dan perintah eksklusif Owner."""
    if not update.effective_user or not update.message:
        return
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("Perintah <code>/help_owner</code> hanya dapat diakses oleh Founder / Owner.", parse_mode="HTML")
        return

    lines = [
        "👑 <b>Panduan Lengkap Perintah Khusus Owner / Founder</b>\n",
        "Berikut ringkasan perintah utama tingkat Owner di sistem Dhruva (detail opsi & tombol interaktif tersedia di sub-menu masing-masing):\n",
        "<b>🎓 Manajemen Generasi & Peran (Role)</b>",
        "• <code>/generasi</code> — Status generasi aktif & panduan sub menu (<code>/generasi_atur &lt;nomor&gt;</code> & <code>/generasi_tutup</code>).",
        "• <code>/setrole [role] @user...</code> — Menetapkan peran user (gunakan <code>/setrole purna all</code> untuk tutup generasi massal).\n",
        "<b>👤 Manajemen Akun & Moderasi</b>",
        "• <code>/pindah_data [lama] [baru]</code> — Migrasi total akun (profil, role, saldo, riwayat).",
        "• <code>/admin_data [id/username]</code> — Ubah paksa profil pengguna tanpa persetujuan.",
        "• <code>/kick [@user|ID]</code> & <code>/kicknot &lt;role...&gt;</code> — Moderasi keluarkan anggota dari grup.",
        "• <code>/grup [nama]</code> & <code>/kickbot &lt;chat_id&gt;</code> — Daftar grup aktif bot (+ filter nama & link) & keluarkan bot dari grup.",
        "• <code>/chat [id/username] [pesan]</code> — Kirim pesan/media langsung ke PM pengguna via bot.\n",
        "<b>🎫 Kode Akses, Rekrutmen & Promosi</b>",
        "• <code>/gencode</code> — Menu interaktif kode registrasi & Warkat Kehormatan (tersedia <code>/gencode [jml]</code> & <code>/gencode_warkat [jml]</code>).",
        "• <code>/setting_charyarthi</code> — Menu saklar buka/tutup pendaftaran Oprec Staf & kuota divisi.",
        "• <code>/soal [divisi]</code> — Manajemen bank soal tes esai seleksi calon staf.",
        "• <code>/acc_charyarthi</code> & <code>/reject_charyarthi</code> — Terima atau tolak pelamar calon staf.",
        "• <code>/promo</code> & <code>/ospek_mode [on|off]</code> — Pengaturan syarat validasi LPM & otomatisasi Ospek.\n",
        "<b>📢 Penyiaran & Komunikasi</b>",
        "• <code>/pfp [daily|weekly]</code> / <code>/post_keep</code> — Forward post (+1 Agra), statistik PFP, dan posting manual KEEP ke poster & pembersihan.",
        "• <code>/broadcast [role|all] [pesan]</code> — Kirim pesan siaran resmi dari bot ke pengguna.",
        "• <code>/trigger</code> — Menu pembuatan dan pengelolaan auto-reply kata kunci bot.\n",
        "<b>📜 Kelulusan & Transkrip Akademik</b>",
        "• <code>/export_kelulusan [zip|sync]</code> — Render massal ijazah, transkrip, arsip JSON, atau sinkronisasi Excel (<code>/sync_kelulusan</code>).",
        "• <code>/export_photos</code> — Unduh berkas ZIP seluruh arsip pasfoto mahasiswa.",
        "• <code>/transkrip</code> & <code>/ijazah [nim/nama]</code> — Cetak dokumen kelulusan mahasiswa tertentu.\n",
        "<b>♻️ Reset Sistem & Pemeliharaan</b>",
        "• <code>/owner_reset</code> — Menu interaktif reset data sistem (atau pintasan <code>/orreset_user</code> & <code>/orreset_agra</code>).",
        "• <code>/reload</code> — Muat ulang modul & konfigurasi tanpa restart bot.",
        "• <code>/pull</code> & <code>/push [pesan]</code> — Sinkronisasi dua arah repositori Git VPS ke GitHub.\n",
        "<i>Catatan: Seluruh perintah standar (/daftar, /presensi, /tagall, /tugas, dll.) juga tetap dapat digunakan oleh Owner.</i>"
    ]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")


async def cmd_profile(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    requester_id = update.effective_user.id
    requester_row = await user_row(conn, db, requester_id)
    requester_role = requester_row["role"] if requester_row else ROLE_STUDENT

    parts = (update.message.text or "").split()
    target_id = requester_id
    is_target_lookup = False
    if len(parts) >= 2:
        if requester_role not in (ROLE_OWNER, ROLE_ADMIN):
            await update.message.reply_text(
                "Hanya admin/owner yang bisa cek profil user lain."
            )
            return
        token = parts[1].strip()
        if token.isdigit() and int(token) > 0:
            if len(token) < 8:
                cur = await conn.execute("SELECT telegram_id FROM users ORDER BY created_at ASC, telegram_id ASC LIMIT 1 OFFSET ?", (int(token)-1,))
                rkr = await cur.fetchone()
                if not rkr:
                    await update.message.reply_text("User dengan No. ID tsb tidak ditemukan.")
                    return
                target_id = rkr["telegram_id"]
            else:
                target_id = int(token)
        else:
            ids = await db.find_ids_by_usernames(conn, [token])
            if not ids:
                await update.message.reply_text("User tidak ditemukan.")
                return
            target_id = ids[0]
        is_target_lookup = True

    row = await user_row(conn, db, target_id)
    if is_target_lookup and not row:
        await update.message.reply_text("User tidak ditemukan.")
        return
    profile = profile_from_row(row)
    agra = await db.agra_total(conn, target_id) if row else 0
    requester_prof = profile_from_row(requester_row) if requester_row else {}
    show_raw = can_view_sensitive_logs(requester_role, requester_prof) and not is_target_lookup
    
    cur = await conn.execute("SELECT created_at FROM users WHERE telegram_id = ?", (target_id,))
    rt = await cur.fetchone()
    if rt:
        ca = rt["created_at"]
        cur = await conn.execute("SELECT COUNT(*) AS n FROM users WHERE created_at < ? OR (created_at = ? AND telegram_id <= ?)", (ca, ca, target_id))
        rr = await cur.fetchone()
        reg_id = f"{(rr['n'] or 1):04d}"
    else:
        reg_id = "0000"

    text = format_profile_card(
        row,
        profile=profile,
        agra=agra,
        show_internal=show_raw,
        user_role=row["role"] if row else ROLE_STUDENT,
    )
    await update.message.reply_text(
        f"<b>No. ID</b>: <code>{reg_id}</code>\n\n{text}",
        disable_web_page_preview=True #hapus koma ke baris ini kalo pengen ada thumbnail di bawah
    )


def _format_birth_date(raw: str) -> str:
    raw = (raw or "").strip()
    if len(raw) != 6 or not raw.isdigit():
        return raw or "—"
    dd = raw[:2]
    mm = raw[2:4]
    yy = raw[4:]
    
    months = {
        "01": "Januari", "02": "Februari", "03": "Maret", "04": "April",
        "05": "Mei", "06": "Juni", "07": "Juli", "08": "Agustus",
        "09": "September", "10": "Oktober", "11": "November", "12": "Desember"
    }
    m_name = months.get(mm, mm)
    
    y = int(yy)
    if y >= 50:
        year = f"19{yy}"
    else:
        year = f"20{yy}"
        
    return f"{dd} {m_name} {year}"


async def cmd_profile_dtl(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    requester_id = update.effective_user.id
    requester_row = await user_row(conn, db, requester_id)
    requester_role = requester_row["role"] if requester_row else ROLE_STUDENT

    parts = (update.message.text or "").split()
    target_id = requester_id
    if len(parts) >= 2:
        if requester_role not in (ROLE_OWNER, ROLE_ADMIN):
            await update.message.reply_text(
                "Hanya admin/owner yang bisa cek profil dtl user lain."
            )
            return
        token = parts[1].strip()
        if token.isdigit() and int(token) > 0:
            if len(token) < 8:
                cur = await conn.execute("SELECT telegram_id FROM users ORDER BY created_at ASC, telegram_id ASC LIMIT 1 OFFSET ?", (int(token)-1,))
                rkr = await cur.fetchone()
                if not rkr:
                    await update.message.reply_text("User dengan No. ID tsb tidak ditemukan.")
                    return
                target_id = rkr["telegram_id"]
            else:
                target_id = int(token)
        else:
            ids = await db.find_ids_by_usernames(conn, [token])
            if not ids:
                await update.message.reply_text("User tidak ditemukan.")
                return
            target_id = ids[0]

    row = await user_row(conn, db, target_id)
    if not row:
        await update.message.reply_text("User tidak ditemukan.")
        return
    
    profile = profile_from_row(row)
    
    cur = await conn.execute("SELECT created_at FROM users WHERE telegram_id = ?", (target_id,))
    rt = await cur.fetchone()
    if rt:
        ca = rt["created_at"]
        cur = await conn.execute("SELECT COUNT(*) AS n FROM users WHERE created_at < ? OR (created_at = ? AND telegram_id <= ?)", (ca, ca, target_id))
        rr = await cur.fetchone()
        reg_id = f"{(rr['n'] or 1):04d}"
    else:
        reg_id = "0000"

    full_name = profile.get("full_name") or "—"
    muse = profile.get("muse") or "—"
    birth_date = _format_birth_date(profile.get("birth_date"))

    text = (
        f"<b>No. ID</b>: <code>{reg_id}</code>\n"
        f"<b>Role</b>: {role_display(row['role'])}\n"
        f"<b>Nama Lengkap</b>: {full_name}\n"
        f"<b>Muse</b>: {muse}\n"
        f"<b>Tanggal Lahir</b>: {birth_date}"
    )
    
    join_reason = profile.get("join_reason")
    if join_reason:
        text += f"\n<b>Alasan Bergabung</b>: {join_reason}"

    await update.message.reply_text(
        text,
        disable_web_page_preview=True
    )


async def cmd_lengkapi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    uid = update.effective_user.id
    row = await user_row(conn, db, uid)
    if not row:
        await update.message.reply_text("Ketik /start dulu.")
        return
    profile = profile_from_row(row)
    role = row["role"]
    if _is_lengkapi_done(profile):
        await update.message.reply_text(
            "Data awal sudah dilengkapi. Untuk perubahan pakai /ubah."
        )
        return
    miss = missing_required_fields(profile, role)
    if not miss:
        await db.set_profile_partial(conn, uid, {LENGKAPI_DONE_KEY: True})
        if role == "internal":
            await update.message.reply_text(
                "Data awal sudah lengkap. Selanjutnya gunakan /ubah untuk perubahan.\n\n✨ Silakan buat kontrak kerja Anda dengan mengetik /kontrak."
            )
        elif role == "maba":
            if "maba_group" not in profile:
                await update.message.reply_text(
                    "Data awal sudah lengkap. Selanjutnya gunakan /ubah untuk perubahan.\n\n"
                    "Anda belum dimasukkan ke Kelompok Maba karena belum menukarkan Kode Akses (Gencode). "
                    "Silakan pantau Grup OSPEK untuk mendapatkan instruksi lebih lanjut."
                )
            else:
                mg = int(profile.get("maba_group", 1))
                link = "(Grup kelompok belum disetel oleh admin)"
                try:
                    if len(MABA_GROUP_GIDS) >= mg:
                        gid = MABA_GROUP_GIDS[mg - 1]
                        invite = await context.bot.create_chat_invite_link(
                            chat_id=gid, 
                            member_limit=1, 
                            name=f"Maba {uid}"
                        )
                        link = invite.invite_link
                except Exception as e:
                    log.warning(f"Gagal membuat invite link Maba {uid} di lengkapi: {e}")
                    link = "(Gagal mendapatkan tautan grup. Pastikan bot adalah admin di grup kelompok.)"
                    
                await update.message.reply_text(
                    f"Data awal sudah lengkap. Selanjutnya gunakan /ubah untuk perubahan.\n\n✨ Anda dimasukkan ke Kelompok {MABA_GROUP_NAMES.get(mg, mg)}. Silakan klik link berikut untuk bergabung ke grup kelompok Anda:\n{link}"
                )
        else:
            await update.message.reply_text(
                "Data awal sudah lengkap. Selanjutnya gunakan /ubah untuk perubahan."
            )
        return
    target_fields_raw = miss + optional_fields_still_open(profile, role)
    target_fields = []
    seen = set()
    for f in target_fields_raw:
        if f.key not in seen:
            target_fields.append(f)
            seen.add(f.key)

    await update.message.reply_text(
        "Pilih data yang ingin diisi / diperbarui (langsung tersimpan):",
        reply_markup=_lengkapi_keyboard(target_fields),
    )


async def cmd_ubah(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    uid = update.effective_user.id
    row = await user_row(conn, db, uid)
    if not row:
        await update.message.reply_text("Ketik /start dulu.")
        return

    role = row["role"]
    profile = profile_from_row(row)
    await update.message.reply_text(
        "Pilih data yang ingin <b>diajukan</b> perubahannya (butuh persetujuan admin):",
        reply_markup=_ubah_keyboard(fields_for_role(role, profile)),
    )


def _lengkapi_keyboard(fields) -> InlineKeyboardMarkup:
    rows = []
    for f in fields:
        if f.type == "multi_choice" and f.choices_key:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"✏️ {f.label}",
                        callback_data=f"openlm:{f.key}"[:64],
                    )
                ]
            )
        elif f.type == "choice" and f.choices_key:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"✏️ {f.label}",
                        callback_data=f"openlc:{f.key}"[:64],
                    )
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"✏️ {f.label}",
                        callback_data=f"openlt:{f.key}"[:64],
                    )
                ]
            )
    rows.append([InlineKeyboardButton("⬅️ Batal", callback_data="cancel_action")])
    return InlineKeyboardMarkup(rows)


def _ubah_keyboard(fields) -> InlineKeyboardMarkup:
    rows = []
    for f in fields:
        if f.type == "multi_choice" and f.choices_key:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"📝 {f.label} (bisa banyak)",
                        callback_data=f"openem:{f.key}"[:64],
                    )
                ]
            )
        elif f.type == "choice" and f.choices_key:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"📝 {f.label}",
                        callback_data=f"openec:{f.key}"[:64],
                    )
                ]
            )
        else:
            rows.append(
                [
                    InlineKeyboardButton(
                        f"📝 {f.label}",
                        callback_data=f"openet:{f.key}"[:64],
                    )
                ]
            )
    rows.append([InlineKeyboardButton("⬅️ Batal", callback_data="cancel_action")])
    return InlineKeyboardMarkup(rows)


def _admin_profile_keyboard() -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for f in PROFILE_FIELDS:
        if f.key == "student_id": # baru
            continue # baru
        suf = (
            " (multi)"
            if f.type == "multi_choice"
            else (" (teks)" if f.type == "text" else "")
        )
        rows.append(
            [
                InlineKeyboardButton(
                    f.label + suf,
                    callback_data=f"adgo:{f.key}"[:64],
                )
            ]
        )
    rows.append([
        InlineKeyboardButton("Selesai", callback_data="adgo:__done__"[:64]),
        InlineKeyboardButton("⬅️ Batal", callback_data="cancel_action")
    ])
    return InlineKeyboardMarkup(rows)


async def on_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data or not q.from_user:
        return
    data = q.data
    conn = _conn(context)
    db = _db(context)
    uid = q.from_user.id

    if data == "cancel_action":
        await q.answer("Aksi dibatalkan.")
        await db.set_onboarding_step(conn, uid, None)
        if context.user_data is not None:
            context.user_data.pop("temp_ans_q", None)
            context.user_data.pop("temp_ec_faculty", None)
            context.user_data.pop("temp_ec_sfaculty", None)
            context.user_data.pop(ADMIN_TARGET_KEY, None)
            context.user_data.pop(MULTI_UD_KEY, None)
            context.user_data.pop("trigger_draft", None)
            context.user_data.pop("tugas_submission", None)
            context.user_data.pop("manos_message", None)
        try:
            await q.edit_message_text("Aksi dibatalkan.")
        except Exception as e:
            log.warning("cancel_action edit error: %s", e)
        return

    if data.startswith("pub:"):
        await q.answer()
        action = data.split(":")[1]
        
        if action == "hubungi":
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("Kirim undangan acara.", callback_data="pub:undangan")],
                [InlineKeyboardButton("Seputar kemitraan dan sejenisnya.", callback_data="pub:medpart")],
                [InlineKeyboardButton("Menghubungi staf SDM.", callback_data="pub:hrd")],
                [InlineKeyboardButton("Menghubungi staf Akademik.", callback_data="pub:akademik")],
                [InlineKeyboardButton("⬅️ Kembali", callback_data="pub:back")]
            ])
            try:
                await q.edit_message_text("Pilih instansi yang ingin Anda hubungi:", reply_markup=keyboard)
            except Exception as e:
                log.warning("pub:hubungi edit error: %s", e)
            
        elif action == "back":
            row_u = await user_row(conn, db, q.from_user.id)
            profile_u = profile_from_row(row_u) if row_u else {}
            if row_u and (row_u["onboarding_step"] or "") == "INPUT_CODE":
                await db.set_onboarding_step(conn, q.from_user.id, None)

            buttons = []
            is_open = await is_charyarthi_oprec_open(db, conn)
            if is_open:
                active_divs = await get_active_charyarthi_divisions(db, conn)
                if active_divs:
                    buttons.append([InlineKeyboardButton("📝 Pendaftaran Charya (Staf)", callback_data="charyarthi:start")])
            
            buttons.extend([
                [InlineKeyboardButton("👤 Daftar Akun Publik", callback_data="openlt:full_name")],
                [InlineKeyboardButton("📦 Pakai Kode Akademik", callback_data="pub:kode")],
                [InlineKeyboardButton("📞 Hubungi Instansi", callback_data="pub:hubungi")],
                [InlineKeyboardButton("💬 Pertanyaan Lainnya", callback_data="pub:lainnya")]
            ])
            keyboard = InlineKeyboardMarkup(buttons)
            try:
                await q.edit_message_text("Selamat datang! Silakan pilih menu berikut:", reply_markup=keyboard)
            except Exception as e:
                log.warning("pub:back edit error: %s", e)

        elif action in ("undangan", "medpart", "hrd", "akademik"):
            if action == "undangan":
                username = "@dhruvaekagrabot"
            elif action == "medpart":
                username = "@dhruvamitrabot"
            elif action == "hrd":
                username = "@HRDhruvabot"
            else:
                username = "@acadhruvabot"
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Kembali", callback_data="pub:hubungi")]
            ])
            try:
                await q.edit_message_text(f"Silakan menghubungi {username}. Klik kembali untuk ke menu sebelumnya.", reply_markup=keyboard)
            except Exception as e:
                log.warning("pub:action edit error: %s", e)
        elif action == "lainnya":
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Kembali", callback_data="pub:back")]
            ])
            try:
                await q.edit_message_text("Silakan ketik pertanyaan Anda. Pesan Anda akan langsung diteruskan ke tim kami.", reply_markup=keyboard)
            except Exception as e:
                log.warning("pub:lainnya edit error: %s", e)
        elif action == "kode":
            conn = _conn(context)
            db = _db(context)
            await db.set_onboarding_step(conn, q.from_user.id, "INPUT_CODE")
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Kembali", callback_data="pub:back")]
            ])
            try:
                await q.edit_message_text("Silakan ketikkan kode akses yang Anda terima dari pihak akademik (huruf besar):", reply_markup=keyboard)
            except Exception as e:
                log.warning("pub:kode edit error: %s", e)
        return

    if data.startswith("gencode:"):
        await q.answer()
        if not is_owner(uid):
            await q.answer("Hanya owner yang berhak mengakses menu ini.", show_alert=True)
            return

        action = data.split(":")[1]
        if action == "menu":
            cur_std = await conn.execute("SELECT COUNT(*) as c FROM access_codes WHERE used_by IS NULL")
            row_std = await cur_std.fetchone()
            count_std = int(row_std["c"]) if row_std else 0

            cur_wkt = await conn.execute("SELECT COUNT(*) as c FROM warkat_codes WHERE used_by IS NULL")
            row_wkt = await cur_wkt.fetchone()
            count_wkt = int(row_wkt["c"]) if row_wkt else 0

            current_gen = int(await db.get_setting(conn, "current_generasi", "1"))

            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton(f"📦 Kode Standar Tersedia ({count_std})", callback_data="gencode:avail_std")],
                [InlineKeyboardButton(f"📜 Warkat Kehormatan Tersedia ({count_wkt})", callback_data="gencode:avail_wkt")],
            ])

            menu_text = (
                "🎫 <b>Manajemen Kode Akses & Warkat Kehormatan</b>\n\n"
                f"<b>Status Stok Saat Ini (Generasi {current_gen}):</b>\n"
                f"• Kode Akses Standar Tersedia: <b>{count_std}</b> kode\n"
                f"• Warkat Kehormatan Tersedia: <b>{count_wkt}</b> warkat\n\n"
                "<b>Sub Menu / Perintah Terkait:</b>\n"
                "• <code>/gencode &lt;jumlah&gt; [role]</code> — Membuat kode akses registrasi baru (default: student).\n"
                "  <i>Contoh:</i> <code>/gencode 5 student</code> atau <code>/gencode 1 bem</code>\n"
                "• <code>/gencode_avail</code> — Melihat daftar kode akses standar yang belum diklaim.\n"
                "• <code>/gencode_warkat [jumlah]</code> (atau <code>/genwarkat</code>) — Membuat Warkat Kehormatan.\n"
                "  <i>Contoh:</i> <code>/gencode_warkat 3</code>\n"
                "• <code>/gencode_warkat_avail</code> (atau <code>/genwarkat_avail</code>) — Melihat daftar Warkat Kehormatan yang belum digunakan."
            )
            try:
                await q.edit_message_text(menu_text, reply_markup=keyboard, parse_mode="HTML")
            except Exception as e:
                log.warning("gencode:menu edit error: %s", e)
            return

        elif action == "avail_std":
            cur = await conn.execute("SELECT code, target_role FROM access_codes WHERE used_by IS NULL ORDER BY created_at DESC")
            rows = await cur.fetchall()
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Kembali", callback_data="gencode:menu")]
            ])
            if not rows:
                await q.edit_message_text("ℹ️ Tidak ada kode akses standar yang tersedia (semua sudah diklaim).", reply_markup=keyboard)
                return
            lines = [f"📦 <b>Terdapat {len(rows)} Kode Akses Standar Belum Diklaim:</b>\n"]
            for r in rows:
                lines.append(f"• <code>{r['code']}</code> (Role: <code>{r['target_role']}</code>)")
            buf = []
            char_count = 0
            for l in lines:
                if char_count + len(l) + 1 > 3800:
                    buf.append("\n<i>...(terpotong karena batas panjang pesan Telegram)</i>")
                    break
                buf.append(l)
                char_count += len(l) + 1
            await q.edit_message_text("\n".join(buf), reply_markup=keyboard, parse_mode="HTML")
            return

        elif action == "avail_wkt":
            rows = await db.get_available_warkat_codes(conn)
            keyboard = InlineKeyboardMarkup([
                [InlineKeyboardButton("⬅️ Kembali", callback_data="gencode:menu")]
            ])
            if not rows:
                await q.edit_message_text("ℹ️ Tidak ada Warkat Kehormatan yang belum digunakan.", reply_markup=keyboard)
                return
            current_gen = int(await db.get_setting(conn, "current_generasi", "1"))
            lines = [f"📜 <b>Terdapat {len(rows)} Warkat Kehormatan Belum Digunakan (Gen {current_gen}):</b>\n"]
            now = time.time()
            for r in rows:
                charya_status = "✅ Aktif" if now <= r["expires_charya"] else "❌ Expired"
                pravesa_status = "✅ Aktif" if current_gen <= r["max_generasi"] else "❌ Expired"
                lines.append(
                    f"• <code>{r['code']}</code> | Charya: {charya_status} | Pravesa: {pravesa_status} (s/d Gen {r['max_generasi']})"
                )
            buf = []
            char_count = 0
            for l in lines:
                if char_count + len(l) + 1 > 3800:
                    buf.append("\n<i>...(terpotong karena batas panjang pesan Telegram)</i>")
                    break
                buf.append(l)
                char_count += len(l) + 1
            await q.edit_message_text("\n".join(buf), reply_markup=keyboard, parse_mode="HTML")
            return

    if data.startswith("maba:"):
        action = data.split(":")[1]
        conn = _conn(context)
        db = _db(context)
        
        if action == "start":
            await q.answer()
            user_r = await user_row(conn, db, uid)
            prof = profile_from_row(user_r) if user_r else {}
            if prof.get("full_name"):
                await db.set_onboarding_step(conn, uid, "MABA_REASON")
                await q.edit_message_text(
                    f"Pendaftaran Mahasiswa Baru.\n\nNama Lengkap: <b>{html.escape(prof['full_name'])}</b> (Sudah terisi)\n\nSilakan ketikkan <b>Alasan Bergabung</b> Anda:",
                    parse_mode="HTML"
                )
            else:
                await db.set_onboarding_step(conn, uid, "MABA_NAME")
                await q.edit_message_text("Pendaftaran Mahasiswa Baru.\nSilakan ketikkan <b>Nama Lengkap</b> Anda:", parse_mode="HTML")
        elif action == "verify":
            # This is called when they click "Verifikasi Kembali" after following channels
            # We need to check channels here. But we need their chat info.
            # We can check channel status here.
            text_verify, all_followed = await build_maba_verification_text(context, uid)
                    
            if not all_followed:
                await q.answer()
                await q.edit_message_text(
                    text_verify,
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Verifikasi Kembali", callback_data="maba:verify")]]),
                    parse_mode="HTML"
                )
                return
                
            # If all followed, set onboarding step to MABA_PROMO_WAIT
            await db.set_onboarding_step(conn, uid, "MABA_PROMO_WAIT")
            await q.answer()
            
            instruction_text = (
                "✅ Channel berhasil diverifikasi!\n\n"
                "<b>Langkah Terakhir:</b>\n"
                "Sebelum kamu mendapatkan link grup OSPEK, silakan lakukan minimal <b>1x promosi</b> (menyebar postingan OPSTUD ke minimal 1 LPM atau share di Telegram Story).\n\n"
                "Kirimkan buktinya ke sini dengan format:\n"
                "<code>/lpm &lt;link_pesan&gt;</code> atau <code>/story &lt;link_story&gt;</code>\n\n"
                "Jika sistem sudah membalas '<i>Link berhasil divalidasi</i>', klik tombol di bawah ini untuk mengambil link grup OSPEK-mu."
            )
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🎁 Ambil Link OSPEK", callback_data="maba:claim_ospek")]])
            await q.edit_message_text(instruction_text, reply_markup=kb, parse_mode="HTML")
            
        elif action == "claim_ospek":
            promo_count = await db.count_valid_promos(conn, uid)
            if promo_count < 1:
                await q.answer("❌ Kamu belum melakukan promosi atau sistem masih memvalidasinya. Tunggu sampai ada notifikasi berhasil!", show_alert=True)
                return

            await q.answer()
            await db.set_role(conn, uid, ROLE_MABA)
            await db.set_onboarding_step(conn, uid, None)
            
            success_text = "✅ Berhasil! Persyaratan promo terpenuhi. Anda resmi terdaftar sebagai Mahasiswa Baru.\n\n"
            if MABA_GROUP_LINK:
                success_text += f"Silakan bergabung ke grup OSPEK melalui link berikut:\n{MABA_GROUP_LINK}\n\nKegiatan promosi dapat tetap dilanjutkan dengan mengirim format: <code>/lpm &lt;link_pesan&gt;</code> atau <code>/story &lt;link_story&gt;</code>\n\n (Hadiah <b>1 Agra</b> per 1 sebaran LPM dan <b>3 Agra</b> per 1 <i>post story</i>)"
            else:
                success_text += "Grup OSPEK belum diatur oleh admin. Silakan tunggu informasi selanjutnya."
                
            await q.edit_message_text(success_text, disable_web_page_preview=True, parse_mode="HTML")
            
            if PENDAFTAR_CH_ID:
                try:
                    row_tmp = await user_row(conn, db, uid)
                    prof_tmp = profile_from_row(row_tmp)
                    first_name_tmp = row_tmp["first_name"] if row_tmp and row_tmp["first_name"] else "Tanpa Nama"
                    name_tmp = html.escape(str(prof_tmp.get("full_name") or first_name_tmp))
                    reason_tmp = html.escape(str(prof_tmp.get("join_reason") or "-"))
                    username_tmp = f"@{html.escape(row_tmp['username'])}" if row_tmp and row_tmp["username"] else "-"
                    msg_pendaftar = f"<b>Nama:</b> <a href=\"tg://user?id={uid}\">{name_tmp}</a>\n<b>Username:</b> {username_tmp}\n<b>Alasan Bergabung:</b> {reason_tmp}\n<b>ID:</b> <code>{uid}</code>"
                    await context.bot.send_message(chat_id=PENDAFTAR_CH_ID, text=msg_pendaftar, parse_mode="HTML")
                except Exception as e:
                    log.warning("Gagal mengirim info pendaftar ke %s: %s", PENDAFTAR_CH_ID, e)
            
        return

    if data.startswith("warkat:"):
        await handle_warkat_callback(update, context)
        return

    if data.startswith("charyarthi:"):
        action = data.split(":")[1]
        conn = _conn(context)
        db = _db(context)

        if action == "start":
            is_open = await is_charyarthi_oprec_open(db, conn)
            active_divs = await get_active_charyarthi_divisions(db, conn)
            if not is_open or not active_divs:
                await q.answer("Pendaftaran Charya saat ini sedang ditutup atau belum ada divisi yang dibuka.", show_alert=True)
                return
            user_r = await user_row(conn, db, uid)
            if user_r:
                if user_r["role"] == ROLE_CHARYARTHI:
                    await q.answer("Anda sudah terdaftar sebagai Chāryārthī (dalam antrean seleksi).", show_alert=True)
                    return
                if user_r["role"] in (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL):
                    await q.answer("Anda sudah berstatus Charya / Petinggi.", show_alert=True)
                    return
                if user_r["role"] in (ROLE_STUDENT, ROLE_MABA, ROLE_BEM):
                    await q.answer("Mahasiswa aktif belum dapat melamar menjadi staf. Anda harus menjadi alumni terlebih dahulu.", show_alert=True)
                    return

            prof = profile_from_row(user_r) if user_r else {}
            if prof.get("application_status") == "REJECTED":
                await db.set_profile_partial(conn, uid, {"application_status": None})
                prof["application_status"] = None

            if prof.get("full_name"):
                await db.set_onboarding_step(conn, uid, "CHARYARTHI_REASON")
                await q.answer()
                cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="charyarthi:cancel")]])
                await q.edit_message_text(
                    f"Pendaftaran Chāryārthī (Calon Staf).\n\nNama Lengkap: <b>{html.escape(prof['full_name'])}</b> (Sudah terisi)\n\nSilakan ketikkan <b>Alasan Anda Mendaftar Menjadi Staf</b>:",
                    parse_mode="HTML",
                    reply_markup=cancel_kb
                )
                return

            await q.answer()
            await db.set_onboarding_step(conn, uid, "CHARYARTHI_NAME")
            cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data="charyarthi:cancel")]])
            await q.edit_message_text(
                "🏛 <b>Pendaftaran Chāryārthī (Calon Staf)</b>\n\n"
                "Selamat datang di formulir pendaftaran calon staf Dhruva.\n"
                "Silakan ketikkan <b>Nama Lengkap</b> Anda:",
                reply_markup=cancel_kb,
                parse_mode="HTML"
            )
            return

        elif action == "cancel":
            await db.set_onboarding_step(conn, uid, None)
            await db.set_profile_partial(conn, uid, {
                "target_division_1": None,
                "target_division_2": None,
                "target_division_3": None,
                "charyarthi_reason": None,
                "application_status": None,
            })
            await db.clear_charyarthi_user_answers(conn, uid)
            await q.answer("Pendaftaran Charya dibatalkan.")
            buttons = []
            is_open = await is_charyarthi_oprec_open(db, conn)
            if is_open:
                active_divs = await get_active_charyarthi_divisions(db, conn)
                if active_divs:
                    buttons.append([InlineKeyboardButton("📝 Pendaftaran Charya (Staf)", callback_data="charyarthi:start")])
            buttons.extend([
                [InlineKeyboardButton("👤 Daftar Akun Publik", callback_data="openlt:full_name")],
                [InlineKeyboardButton("📦 Pakai Kode Akademik", callback_data="pub:kode")],
                [InlineKeyboardButton("📞 Hubungi Instansi", callback_data="pub:hubungi")],
                [InlineKeyboardButton("💬 Pertanyaan Lainnya", callback_data="pub:lainnya")]
            ])
            try:
                await q.edit_message_text("Selamat datang! Silakan pilih menu berikut:", reply_markup=InlineKeyboardMarkup(buttons))
            except Exception:
                pass
            return

        elif action == "div1":
            parts = data.split(":")
            div1_id = parts[2]
            div1_label = get_division_label(div1_id)

            confirm_text = (
                "⚠️ <b>Konfirmasi Pilihan Divisi</b>\n"
                "━━━━━━━━━━━━━━━━━━━\n\n"
                f"Anda memilih divisi: <b>{html.escape(div1_label)}</b>\n\n"
                "⚠️ <i>Setelah dikonfirmasi, Anda <b>tidak bisa mengganti divisi</b>. "
                "Pastikan pilihan Anda sudah benar.</i>\n\n"
                "💡 Cek ulang jobdesc di @dhruvarsip sebelum memilih.\n\n"
                "Yakin ingin memilih divisi ini?"
            )
            buttons = [
                [InlineKeyboardButton(f"✅ Ya, Saya Yakin Pilih {html.escape(div1_label)}", callback_data=f"charyarthi:confirm_div1:{div1_id}")],
                [InlineKeyboardButton("🔙 Pilih Divisi Lain", callback_data="charyarthi:reselect")],
                [InlineKeyboardButton("❌ Batal Pendaftaran", callback_data="charyarthi:cancel")],
            ]
            await q.answer()
            await q.edit_message_text(
                confirm_text,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="HTML",
            )
            return

        elif action == "confirm_div1":
            parts = data.split(":")
            div1_id = parts[2]
            await db.set_profile_partial(conn, uid, {"target_division_1": div1_id, "target_division_2": None})
            div1_label = get_division_label(div1_id)

            questions = await db.get_charyarthi_questions(conn, div1_id)
            if questions:
                dash_text, dash_kb = await render_charyarthi_quiz_view(uid, div1_id, conn, db)
                await q.answer()
                await q.edit_message_text(dash_text, reply_markup=dash_kb, parse_mode="HTML")
                return

            instruction_text = (
                "📋 <b>Formulir & Persyaratan Pendaftaran Chāryārthī</b>\n\n"
                f"• <b>Divisi Pilihan:</b> {div1_label}\n\n"
                "<b>Langkah Selanjutnya:</b>\n"
                "1️⃣ <b>Isi Formulir Google Form:</b>\n"
                f'Silakan isi berkas pendaftaran melalui tautan: <a href="{CHARYARTHI_GFORM_LINK}">{CHARYARTHI_GFORM_LINK}</a>\n\n'
                "2️⃣ <b>Lakukan Promosi Wajib:</b>\n"
                "Sebarkan postingan promosi ke minimal <b>1 LPM</b> atau bagikan di <b>Telegram Story</b> Anda.\n"
                "Kirimkan buktinya ke bot ini dengan format:\n"
                "<code>/lpm &lt;link_pesan&gt;</code> atau <code>/story &lt;link_story&gt;</code>\n\n"
                "3️⃣ <b>Submit Pendaftaran:</b>\n"
                "Setelah mengisi Google Form dan promosi Anda dinyatakan valid, klik tombol <b>🚀 Submit Pendaftaran</b> di bawah ini."
            )

            buttons = []
            if CHARYARTHI_GFORM_LINK.startswith("http"):
                buttons.append([InlineKeyboardButton("📋 Buka Google Form", url=CHARYARTHI_GFORM_LINK)])
            buttons.append([InlineKeyboardButton("🚀 Submit Pendaftaran", callback_data="charyarthi:submit")])
            buttons.append([InlineKeyboardButton("❌ Batal", callback_data="charyarthi:cancel")])

            await q.answer()
            await q.edit_message_text(
                instruction_text,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="HTML",
                disable_web_page_preview=True
            )
            return

        elif action == "ans_q":
            parts = data.split(":")
            div_id = parts[2]
            qid = int(parts[3])
            q_row = await db.get_charyarthi_question_by_id(conn, qid)
            if not q_row:
                await q.answer("Soal tidak ditemukan.", show_alert=True)
                return
            answers = await db.get_charyarthi_answers(conn, uid, div_id)
            cur_ans = answers.get(qid, "")
            div_lbl = get_division_label(div_id)

            await db.set_onboarding_step(conn, uid, f"CHARYARTHI_ANS:{div_id}:{qid}")
            msg_text = (
                f"📝 <b>Soal No. {q_row['question_order']} — Divisi {html.escape(div_lbl)}</b>\n"
                "━━━━━━━━━━━━━━━━━━━\n"
                f"<b>Pertanyaan:</b>\n{html.escape(q_row['question_text'])}\n"
                "━━━━━━━━━━━━━━━━━━━\n\n"
            )
            if cur_ans:
                if len(cur_ans) > 2000:
                    ans_disp = html.escape(cur_ans[:2000]) + f"\n\n<i>... [teks dipotong di pratinjau, tersimpan lengkap {len(cur_ans)} karakter]</i>"
                else:
                    ans_disp = html.escape(cur_ans)
                msg_text += f"<i>Jawaban Anda saat ini:</i>\n<blockquote>{ans_disp}</blockquote>\n\n"
            msg_text += "Silakan ketikkan jawaban Anda di bawah ini dan kirimkan ke bot (maksimal 4000 karakter):"
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔙 Kembali ke Menu Soal", callback_data=f"charyarthi:back_quiz:{div_id}")]])
            await q.answer()
            await q.edit_message_text(msg_text, reply_markup=kb, parse_mode="HTML")
            return

        elif action == "back_quiz":
            parts = data.split(":")
            div_id = parts[2]
            await db.set_onboarding_step(conn, uid, None)
            dash_text, dash_kb = await render_charyarthi_quiz_view(uid, div_id, conn, db)
            await q.answer()
            await q.edit_message_text(dash_text, reply_markup=dash_kb, parse_mode="HTML")
            return

        elif action == "preview":
            parts = data.split(":")
            div_id = parts[2]
            questions = await db.get_charyarthi_questions(conn, div_id)
            answers = await db.get_charyarthi_answers(conn, uid, div_id)
            div_lbl = get_division_label(div_id)
            prev_lines = [f"👁 <b>Pratinjau Jawaban Tes ({html.escape(div_lbl)})</b>\n━━━━━━━━━━━━━━━━━━━\n"]
            for q_item in questions:
                qid = q_item["id"]
                q_order = q_item["question_order"]
                q_txt = q_item["question_text"]
                ans_raw = answers.get(qid, "")
                if not ans_raw.strip():
                    ans_disp = "<i>(Belum diisi)</i>"
                elif len(ans_raw) > 1200:
                    ans_disp = html.escape(ans_raw[:1200]) + f"\n<i>... [dipotong di ringkasan, tersimpan {len(ans_raw)} karakter]</i>"
                else:
                    ans_disp = html.escape(ans_raw)
                prev_lines.append(f"<b>{q_order}. {html.escape(q_txt)}</b>\n<blockquote>{ans_disp}</blockquote>\n")
            prev_lines.append("━━━━━━━━━━━━━━━━━━━\n<i>Anda dapat kembali untuk mengubah jawaban atau lanjut ke pendaftaran.</i>")
            prev_text = "\n".join(prev_lines)

            total_q = len(questions)
            answered_count = sum(1 for q_item in questions if q_item["id"] in answers and answers[q_item["id"]].strip())

            # Jika teks gabungan melebihi batas aman telegram (3500 karakter), otomatis alihkan ke pratinjau per soal
            if len(prev_text) > 3500 and total_q > 0:
                p_text, p_kb = await render_charyarthi_quiz_preview_page(uid, div_id, 0, conn, db)
                await q.answer()
                await q.edit_message_text(p_text, reply_markup=p_kb, parse_mode="HTML")
                return

            ready_btn = (
                InlineKeyboardButton("🚀 Lanjut ke Berkas & Submit", callback_data=f"charyarthi:ready:{div_id}")
                if (total_q == 0 or answered_count == total_q)
                else InlineKeyboardButton(f"⏳ Belum Lengkap ({answered_count}/{total_q})", callback_data="charyarthi:not_ready")
            )
            buttons_prev = [
                [InlineKeyboardButton("📄 Lihat Per Nomor Soal", callback_data=f"charyarthi:prev_q:{div_id}:0")],
                [InlineKeyboardButton("🔙 Kembali ke Menu Soal", callback_data=f"charyarthi:back_quiz:{div_id}")],
                [ready_btn]
            ]
            await q.answer()
            await q.edit_message_text(prev_text, reply_markup=InlineKeyboardMarkup(buttons_prev), parse_mode="HTML")
            return

        elif action == "prev_q":
            parts = data.split(":")
            div_id = parts[2]
            p_idx = int(parts[3]) if len(parts) > 3 else 0
            p_text, p_kb = await render_charyarthi_quiz_preview_page(uid, div_id, p_idx, conn, db)
            await q.answer()
            await q.edit_message_text(p_text, reply_markup=p_kb, parse_mode="HTML")
            return

        elif action == "noop":
            await q.answer()
            return

        elif action == "reset_confirm":
            parts = data.split(":")
            div_id = parts[2]
            div_lbl = get_division_label(div_id)
            warn_text = (
                "⚠️ <b>Konfirmasi Reset Jawaban Tes</b>\n"
                "━━━━━━━━━━━━━━━━━━━\n\n"
                f"Apakah Anda yakin ingin menghapus <b>seluruh jawaban tes</b> untuk divisi <b>{html.escape(div_lbl)}</b>?\n\n"
                "⚠️ Tindakan ini akan mengosongkan semua jawaban yang telah Anda ketik dan tidak dapat dibatalkan."
            )
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("🗑 Ya, Hapus Semua Jawaban", callback_data=f"charyarthi:do_reset:{div_id}")],
                [InlineKeyboardButton("🔙 Batal (Kembali)", callback_data=f"charyarthi:back_quiz:{div_id}")]
            ])
            await q.answer()
            await q.edit_message_text(warn_text, reply_markup=kb, parse_mode="HTML")
            return

        elif action == "do_reset":
            parts = data.split(":")
            div_id = parts[2]
            await db.clear_charyarthi_user_answers(conn, uid, div_id)
            await q.answer("✅ Seluruh jawaban tes divisi Anda berhasil dihapus/direset.", show_alert=True)
            dash_text, dash_kb = await render_charyarthi_quiz_view(uid, div_id, conn, db)
            await q.edit_message_text(dash_text, reply_markup=dash_kb, parse_mode="HTML")
            return

        elif action == "not_ready":
            await q.answer("Silakan lengkapi seluruh pertanyaan terlebih dahulu sebelum melanjutkan.", show_alert=True)
            return

        elif action == "ready":
            parts = data.split(":")
            div_id = parts[2]
            div_lbl = get_division_label(div_id)
            instruction_text = (
                "📋 <b>Formulir & Persyaratan Pendaftaran Chāryārthī</b>\n\n"
                f"• <b>Divisi Pilihan:</b> {div_lbl}\n"
                "• <b>Status Tes Divisi:</b> ✅ Seluruh Soal Telah Terisi\n\n"
                "<b>Langkah Selanjutnya:</b>\n"
                "1️⃣ <b>Isi Formulir Google Form:</b>\n"
                f'Silakan isi berkas pendaftaran melalui tautan: <a href="{CHARYARTHI_GFORM_LINK}">{CHARYARTHI_GFORM_LINK}</a>\n\n'
                "2️⃣ <b>Lakukan Promosi Wajib:</b>\n"
                "Sebarkan postingan promosi ke minimal <b>1 LPM</b> atau bagikan di <b>Telegram Story</b> Anda.\n"
                "Kirimkan buktinya ke bot ini dengan format:\n"
                "<code>/lpm &lt;link_pesan&gt;</code> atau <code>/story &lt;link_story&gt;</code>\n\n"
                "3️⃣ <b>Submit Pendaftaran:</b>\n"
                "Setelah mengisi Google Form dan promosi Anda dinyatakan valid, klik tombol <b>🚀 Submit Pendaftaran</b> di bawah ini."
            )
            buttons = []
            if CHARYARTHI_GFORM_LINK.startswith("http"):
                buttons.append([InlineKeyboardButton("📋 Buka Google Form", url=CHARYARTHI_GFORM_LINK)])
            buttons.append([InlineKeyboardButton("🚀 Submit Pendaftaran", callback_data="charyarthi:submit")])
            buttons.append([InlineKeyboardButton("📝 Periksa Ulang Jawaban Tes", callback_data=f"charyarthi:back_quiz:{div_id}")])
            buttons.append([InlineKeyboardButton("❌ Batal", callback_data="charyarthi:cancel")])
            await q.answer()
            await q.edit_message_text(
                instruction_text,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="HTML",
                disable_web_page_preview=True
            )
            return

        elif action == "reselect":
            divisions = await get_active_charyarthi_divisions(db, conn)
            buttons = []
            row_btn = []
            for div_id, div_lbl in divisions:
                row_btn.append(InlineKeyboardButton(div_lbl, callback_data=f"charyarthi:div1:{div_id}"))
                if len(row_btn) == 2:
                    buttons.append(row_btn)
                    row_btn = []
            if row_btn:
                buttons.append(row_btn)
            buttons.append([InlineKeyboardButton("❌ Batal", callback_data="charyarthi:cancel")])
            await q.answer()
            await q.edit_message_text("Silakan pilih <b>Divisi</b> yang ingin Anda lamar:", reply_markup=InlineKeyboardMarkup(buttons), parse_mode="HTML")
            return

        elif action == "div2":
            parts = data.split(":")
            div2_arg = parts[2]
            div2_id = None if div2_arg == "skip" else div2_arg
            await db.set_profile_partial(conn, uid, {"target_division_2": div2_id})

            user_r = await user_row(conn, db, uid)
            prof_now = profile_from_row(user_r)
            div1_id = prof_now.get("target_division_1")

            div1_lbl = get_division_label(div1_id)
            div2_lbl = get_division_label(div2_id) if div2_id else "— (Tidak Memilih)"

            instruction_text = (
                "📋 <b>Formulir & Persyaratan Pendaftaran Chāryārthī</b>\n\n"
                f"• <b>Pilihan 1:</b> {div1_lbl}\n"
                f"• <b>Pilihan 2:</b> {div2_lbl}\n\n"
                "<b>Langkah Selanjutnya:</b>\n"
                "1️⃣ <b>Isi Formulir Google Form:</b>\n"
                f'Silakan isi berkas pendaftaran melalui tautan: <a href="{CHARYARTHI_GFORM_LINK}">{CHARYARTHI_GFORM_LINK}</a>\n\n'
                "2️⃣ <b>Lakukan Promosi Wajib:</b>\n"
                "Sebarkan postingan promosi ke minimal <b>1 LPM</b> atau bagikan di <b>Telegram Story</b> Anda.\n"
                "Kirimkan buktinya ke bot ini dengan format:\n"
                "<code>/lpm &lt;link_pesan&gt;</code> atau <code>/story &lt;link_story&gt;</code>\n\n"
                "3️⃣ <b>Submit Pendaftaran:</b>\n"
                "Setelah mengisi Google Form dan promosi Anda dinyatakan valid, klik tombol <b>🚀 Submit Pendaftaran</b> di bawah ini."
            )

            buttons = []
            if CHARYARTHI_GFORM_LINK.startswith("http"):
                buttons.append([InlineKeyboardButton("📋 Buka Google Form", url=CHARYARTHI_GFORM_LINK)])
            buttons.append([InlineKeyboardButton("🚀 Submit Pendaftaran", callback_data="charyarthi:submit")])
            buttons.append([InlineKeyboardButton("❌ Batal", callback_data="charyarthi:cancel")])

            await q.answer()
            await q.edit_message_text(
                instruction_text,
                reply_markup=InlineKeyboardMarkup(buttons),
                parse_mode="HTML",
                disable_web_page_preview=True
            )
            return

        elif action == "submit":
            user_sub_r = await user_row(conn, db, uid)
            prof_sub = profile_from_row(user_sub_r) if user_sub_r else {}
            d1_sub = prof_sub.get("target_division_1")
            if not d1_sub:
                await q.answer("❌ Anda belum memilih divisi. Silakan pilih divisi terlebih dahulu.", show_alert=True)
                return

            if user_sub_r and (user_sub_r["role"] == ROLE_CHARYARTHI or prof_sub.get("application_status") in ("PENDING", "ACCEPTED")):
                await q.answer("Pendaftaran Anda sudah dikirim sebelumnya dan sedang dalam proses peninjauan.", show_alert=True)
                return

            q_sub_list = await db.get_charyarthi_questions(conn, d1_sub)
            if q_sub_list:
                ans_sub_dict = await db.get_charyarthi_answers(conn, uid, d1_sub)
                ans_count = sum(1 for q_item in q_sub_list if q_item["id"] in ans_sub_dict and ans_sub_dict[q_item["id"]].strip())
                if ans_count < len(q_sub_list):
                    await q.answer(
                        f"❌ Soal tes divisi Anda belum lengkap ({ans_count}/{len(q_sub_list)} terisi). Harap selesaikan tes sebelum submit!",
                        show_alert=True
                    )
                    return

            promo_count = await db.count_valid_promos(conn, uid)
            if promo_count < 1:
                await q.answer(
                    "❌ Anda belum melakukan promosi atau sistem masih memvalidasinya.\n"
                    "Kirim /lpm atau /story dan tunggu hingga sistem membalas berhasil!",
                    show_alert=True
                )
                return

            await q.answer()
            await db.set_role(conn, uid, ROLE_CHARYARTHI)
            await db.set_onboarding_step(conn, uid, None)
            await db.set_profile_partial(conn, uid, {
                "application_status": "PENDING",
                "applied_at": time.time()
            })

            success_text = (
                "✅ <b>Pendaftaran Charya Berhasil Dikirim!</b>\n\n"
                "Persyaratan promosi dan formulir pendaftaran telah diterima dengan baik. "
                "Berkas Anda saat ini sedang dalam proses peninjauan oleh Tim Seleksi.\n\n"
                "Hasil kelulusan akan diumumkan langsung melalui bot ini. Terima kasih dan semoga sukses! ✨"
            )
            await q.edit_message_text(success_text, parse_mode="HTML")

            u_row = await user_row(conn, db, uid)
            prof = profile_from_row(u_row)
            first_name = u_row["first_name"] if u_row and u_row["first_name"] else "Tanpa Nama"
            nama = html.escape(str(prof.get("full_name") or first_name))
            uname = f"@{html.escape(u_row['username'])}" if u_row and u_row["username"] else "Tanpa Username"
            d1_id = prof.get("target_division_1")
            d2_id = prof.get("target_division_2")
            d1_lbl = get_division_label(d1_id)
            d2_lbl = get_division_label(d2_id) if d2_id else None

            raw_reason = str(prof.get("charyarthi_reason", "-"))
            if len(raw_reason) > 600:
                reason = html.escape(raw_reason[:600]) + "..."
            else:
                reason = html.escape(raw_reason)

            msg_admin = (
                "📑 <b>PENDAFTARAN CHARYA (CALON STAF)</b>\n"
                "━━━━━━━━━━━━━━━━━━\n"
                f"👤 <b>Nama:</b> <a href=\"tg://user?id={uid}\">{nama}</a>\n"
                f"🔗 <b>Username:</b> {uname}\n"
                f"🆔 <b>ID:</b> <code>{uid}</code>\n"
                f"📝 <b>Alasan Mendaftar:</b> {reason}\n"
                f"🏛 <b>Pilihan 1:</b> {d1_lbl}\n"
            )
            if d2_lbl:
                msg_admin += f"🏛 <b>Pilihan 2:</b> {d2_lbl}\n"
            msg_admin += (
                f"📢 <b>Status Promo:</b> ✅ {promo_count}x Valid\n"
                "📋 <b>Google Form:</b> Telah konfirmasi submit\n"
                f"⏱ <b>Waktu:</b> {format_local_time(time.time())}\n"
                "━━━━━━━━━━━━━━━━━━\n"
                "<i>Cocokkan jawaban di Spreadsheet GForm sebelum memutuskan:</i>"
            )

            admin_buttons = []
            if d2_lbl:
                admin_buttons.append([InlineKeyboardButton(f"✅ Terima Pilihan 1 ({d1_lbl})", callback_data=f"charyarthi:acc:{uid}:1")])
                admin_buttons.append([InlineKeyboardButton(f"✅ Terima Pilihan 2 ({d2_lbl})", callback_data=f"charyarthi:acc:{uid}:2")])
            else:
                admin_buttons.append([InlineKeyboardButton("✅ Terima Menjadi Charya", callback_data=f"charyarthi:acc:{uid}:1")])
            admin_buttons.append([InlineKeyboardButton("❌ Tolak Lamaran", callback_data=f"charyarthi:rej:{uid}")])

            if PENDAFTAR_CH_ID:
                try:
                    sent_pendaftar = await context.bot.send_message(
                        chat_id=PENDAFTAR_CH_ID,
                        text=msg_admin,
                        reply_markup=InlineKeyboardMarkup(admin_buttons),
                        parse_mode="HTML"
                    )
                    if len(raw_reason) > 600:
                        reason_esc = html.escape(raw_reason)
                        if len(reason_esc) > 3200:
                            reason_esc = reason_esc[:3200] + "\n\n<i>... [teks dipotong di channel, tersimpan lengkap di database]</i>"
                        reason_msg = f"📝 <b>Alasan Mendaftar Lengkap — {nama}:</b>\n<blockquote>{reason_esc}</blockquote>"
                        try:
                            await context.bot.send_message(
                                chat_id=PENDAFTAR_CH_ID,
                                text=reason_msg,
                                reply_to_message_id=sent_pendaftar.message_id,
                                parse_mode="HTML"
                            )
                        except Exception:
                            await context.bot.send_message(
                                chat_id=PENDAFTAR_CH_ID,
                                text=reason_msg,
                                parse_mode="HTML"
                            )
                except Exception as e:
                    log.warning("Gagal mengirim info pendaftar charya ke %s: %s", PENDAFTAR_CH_ID, e)

            sdm_target = SDM_CH_ID or SDM_GID
            if sdm_target:
                try:
                    questions = await db.get_charyarthi_questions(conn, d1_id) if d1_id else []
                    answers = await db.get_charyarthi_answers(conn, uid, d1_id) if d1_id else {}
                    if questions:
                        sdm_header = (
                            "📝 <b>JAWABAN TES DIVISI (TIM SDM)</b>\n"
                            "━━━━━━━━━━━━━━━━━━\n"
                            f"👤 <b>Pelamar:</b> <a href=\"tg://user?id={uid}\">{nama}</a> ({uname})\n"
                            f"🆔 <b>ID:</b> <code>{uid}</code>\n"
                            f"📝 <b>Alasan Mendaftar:</b> {reason}\n"
                            f"🏛 <b>Divisi Dilamar:</b> {d1_lbl}\n"
                            f"📝 <b>Total Soal Tes:</b> {len(questions)} Soal (Lengkap Dijawab)\n"
                            f"⏱ <b>Waktu:</b> {format_local_time(time.time())}\n"
                            "━━━━━━━━━━━━━━━━━━\n"
                            "<i>Lihat lembar jawaban pada balasan pesan di bawah:</i>"
                        )
                        sent_sdm_msg = await context.bot.send_message(
                            chat_id=sdm_target,
                            text=sdm_header,
                            parse_mode="HTML"
                        )

                        # Kirim lembar jawaban terstruktur (anti limit 4096 teks)
                        # Memecah jawaban panjang ke sub-chunk agar tidak pernah melebihi 3500 karakter
                        entries = []
                        for q_item in questions:
                            qid = q_item["id"]
                            q_o = q_item["question_order"]
                            q_t = q_item["question_text"]
                            ans_t = answers.get(qid, "-")

                            if len(ans_t) <= 1800:
                                ans_subparts = [ans_t]
                            else:
                                ans_subparts = []
                                cur_p = ""
                                for l in ans_t.splitlines(keepends=True):
                                    if len(cur_p) + len(l) > 1800:
                                        if cur_p:
                                            ans_subparts.append(cur_p)
                                            cur_p = ""
                                        while len(l) > 1800:
                                            ans_subparts.append(l[:1800])
                                            l = l[1800:]
                                        cur_p = l
                                    else:
                                        cur_p += l
                                if cur_p:
                                    ans_subparts.append(cur_p)

                            for idx_p, sub_p in enumerate(ans_subparts):
                                sub_p_esc = html.escape(sub_p)
                                if len(sub_p_esc) > 2800:
                                    sub_p_esc = sub_p_esc[:2750] + "..."
                                if idx_p == 0:
                                    entries.append(f"<b>{q_o}. {html.escape(q_t)}</b>\n<blockquote>{sub_p_esc}</blockquote>\n\n")
                                else:
                                    entries.append(f"<b>{q_o}. (Lanjutan Jawaban)</b>\n<blockquote>{sub_p_esc}</blockquote>\n\n")

                        ans_blocks = []
                        header_first = f"📝 <b>LEMBAR JAWABAN TES DIVISI ({d1_lbl})</b>\n👤 <b>Pelamar:</b> {nama} (<code>{uid}</code>)\n━━━━━━━━━━━━━━━━━━\n\n"
                        header_cont = f"📝 <b>LEMBAR JAWABAN (Lanjutan) — {nama}</b>\n━━━━━━━━━━━━━━━━━━\n\n"

                        cur_block = header_first
                        for entry in entries:
                            if len(cur_block) + len(entry) > 3400:
                                ans_blocks.append(cur_block)
                                cur_block = header_cont + entry
                            else:
                                cur_block += entry
                        if cur_block:
                            ans_blocks.append(cur_block)

                        for blk in ans_blocks:
                            try:
                                await context.bot.send_message(
                                    chat_id=sdm_target,
                                    text=blk,
                                    reply_to_message_id=sent_sdm_msg.message_id,
                                    parse_mode="HTML"
                                )
                            except Exception:
                                try:
                                    await context.bot.send_message(
                                        chat_id=sdm_target,
                                        text=blk,
                                        parse_mode="HTML"
                                    )
                                except Exception as err_send:
                                    log.warning("Gagal mengirim blok jawaban charya ke SDM (%s): %s", sdm_target, err_send)
                    else:
                        sdm_no_q = (
                            "📝 <b>PENDAFTARAN CALON STAF (TIM SDM)</b>\n"
                            "━━━━━━━━━━━━━━━━━━\n"
                            f"👤 <b>Pelamar:</b> <a href=\"tg://user?id={uid}\">{nama}</a> ({uname})\n"
                            f"🆔 <b>ID:</b> <code>{uid}</code>\n"
                            f"📝 <b>Alasan Mendaftar:</b> {reason}\n"
                            f"🏛 <b>Divisi Dilamar:</b> {d1_lbl}\n"
                            "💡 <i>(Divisi ini tidak memerlukan tes esai tertulis tambahan)</i>\n"
                            f"⏱ <b>Waktu:</b> {format_local_time(time.time())}\n"
                            "━━━━━━━━━━━━━━━━━━"
                        )
                        await context.bot.send_message(
                            chat_id=sdm_target,
                            text=sdm_no_q,
                            parse_mode="HTML"
                        )
                except Exception as e:
                    log.warning("Gagal memproses pengiriman jawaban charya ke SDM (%s): %s", sdm_target, e)
            return


        elif action == "acc":
            if not await _can_decide_charyarthi(conn, db, q.from_user.id):
                await q.answer("Hanya Owner, Admin, atau Tim SDM yang berhak memutuskan.", show_alert=True)
                return
            parts = data.split(":")
            target_uid = int(parts[2])
            choice_num = parts[3] if len(parts) > 3 else "1"

            row_t = await user_row(conn, db, target_uid)
            if not row_t:
                await q.answer("Pengguna tidak ditemukan.", show_alert=True)
                return

            prof_t = profile_from_row(row_t)
            if row_t["role"] != ROLE_CHARYARTHI or prof_t.get("application_status") in ("ACCEPTED", "REJECTED"):
                await q.answer(f"⚠️ Lamaran ini sudah pernah diputuskan sebelumnya ({prof_t.get('application_status') or row_t['role']}).", show_alert=True)
                try:
                    await q.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
                return
            if choice_num == "1":
                accepted_div = prof_t.get("target_division_1")
            elif choice_num == "2":
                accepted_div = prof_t.get("target_division_2") or prof_t.get("target_division_1")
            else:
                accepted_div = prof_t.get("target_division_3") or prof_t.get("target_division_1")
            accepted_lbl = get_division_label(accepted_div)

            cur_jabs = normalize_multi_choice_value(prof_t.get("position_detail"))
            if accepted_div and accepted_div not in cur_jabs:
                cur_jabs.append(accepted_div)

            pos_update = resolve_highest_position_id(cur_jabs)
            upd = {
                "position_detail": cur_jabs,
                "application_status": "ACCEPTED",
                "accepted_division": accepted_div,
            }
            if pos_update:
                upd["position"] = pos_update
            await db.set_profile_partial(conn, target_uid, upd)
            await db.set_role(conn, target_uid, ROLE_INTERNAL)

            admin_name = q.from_user.first_name or f"@{q.from_user.username}" or "Admin"
            now_str = format_local_time(time.time())

            try:
                curr_text = q.message.text_html if getattr(q.message, "text_html", None) else html.escape(q.message.text or "")
                new_text = curr_text + f"\n\n✅ <b>DITERIMA</b> di divisi <b>{accepted_lbl}</b> oleh {html.escape(admin_name)} pada {now_str}"
                await q.edit_message_text(new_text, reply_markup=None, parse_mode="HTML")
            except Exception as e:
                log.warning("Gagal edit pesan channel acc charyarthi: %s", e)
                try:
                    await q.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass

            await q.answer("Pelamar berhasil diterima sebagai Charya!")

            try:
                msg_dm = (
                    "🎉 <b>Selamat! Anda Dinyatakan LULUS Seleksi Charya!</b>\n\n"
                    f"Anda resmi diterima sebagai staf Institut Dhruva Ekāgra pada divisi <b>{accepted_lbl}</b>.\n\n"
                    "<b>Langkah Selanjutnya</b>, silakan masuk ke grup staf dengan tautan berikut:\n"
                    "https://t.me/+Q7JFQS6ZV5s5N2Vl"
                )
                await context.bot.send_message(chat_id=target_uid, text=msg_dm, parse_mode="HTML")
            except Exception as e:
                log.warning("Gagal kirim DM acc charyarthi ke %s: %s", target_uid, e)

            applicant_name = prof_t.get("full_name") or row_t["first_name"] or str(target_uid)
            await _notify_sdm_group_charyarthi_decision(
                context,
                accepted=True,
                target_uid=target_uid,
                applicant_name=applicant_name,
                applicant_username=row_t["username"],
                decider_name=admin_name,
                division_label=accepted_lbl,
            )
            return

        elif action == "rej":
            if not await _can_decide_charyarthi(conn, db, q.from_user.id):
                await q.answer("Hanya Owner, Admin, atau Tim SDM yang berhak memutuskan.", show_alert=True)
                return
            parts = data.split(":")
            target_uid = int(parts[2])

            row_t = await user_row(conn, db, target_uid)
            if not row_t:
                await q.answer("Pengguna tidak ditemukan.", show_alert=True)
                return

            prof_t = profile_from_row(row_t)
            if row_t["role"] != ROLE_CHARYARTHI or prof_t.get("application_status") in ("ACCEPTED", "REJECTED"):
                await q.answer(f"⚠️ Lamaran ini sudah pernah diputuskan sebelumnya ({prof_t.get('application_status') or row_t['role']}).", show_alert=True)
                try:
                    await q.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass
                return
            name = prof_t.get("full_name") or row_t["first_name"] or "Pengguna"

            await db.set_role(conn, target_uid, ROLE_PUBLIC)
            await db.set_profile_partial(conn, target_uid, {
                "application_status": "REJECTED",
                "target_division_1": None,
                "target_division_2": None,
                "target_division_3": None,
                "charyarthi_reason": None,
            })
            await db.clear_charyarthi_user_answers(conn, target_uid)

            admin_name = q.from_user.first_name or f"@{q.from_user.username}" or "Admin"
            now_str = format_local_time(time.time())

            try:
                curr_text = q.message.text_html if getattr(q.message, "text_html", None) else html.escape(q.message.text or "")
                new_text = curr_text + f"\n\n❌ <b>DITOLAK</b> oleh {html.escape(admin_name)} pada {now_str} (Rollback ke publik)"
                await q.edit_message_text(new_text, reply_markup=None, parse_mode="HTML")
            except Exception as e:
                log.warning("Gagal edit pesan channel rej charyarthi: %s", e)
                try:
                    await q.edit_message_reply_markup(reply_markup=None)
                except Exception:
                    pass

            await q.answer("Lamaran telah ditolak dan di-rollback ke publik.")

            try:
                msg_dm = (
                    f"Halo <b>{html.escape(name)}</b>,\n\n"
                    "Terima kasih banyak atas antusiasme dan partisipasi Anda dalam Penerimaan Staf Charya.\n\n"
                    "Setelah melalui proses peninjauan berkas, kami menginformasikan bahwa saat ini Anda belum berhasil lolos untuk divisi yang dipilih. Namun, apabila masih berminat untuk bergabung, Anda dipersilakan mendaftar kembali dengan memilih divisi lain.\n\n"
                    "Terima kasih atas pengertiannya dan semoga tetap bersemangat! 🙏"
                )
                await context.bot.send_message(chat_id=target_uid, text=msg_dm, parse_mode="HTML")
            except Exception as e:
                log.warning("Gagal kirim DM rej charyarthi ke %s: %s", target_uid, e)

            await _notify_sdm_group_charyarthi_decision(
                context,
                accepted=False,
                target_uid=target_uid,
                applicant_name=name,
                applicant_username=row_t["username"],
                decider_name=admin_name,
            )
            return

    if data.startswith("soal:"):
        chat_id = q.message.chat_id if q.message else None
        is_auth = (
            is_admin_elevated(q.from_user.id)
            or (SDM_CH_ID and chat_id == SDM_CH_ID)
            or (SDM_GID and chat_id == SDM_GID)
            or (PETINGGI_GID and chat_id == PETINGGI_GID)
        )
        if not is_auth:
            conn = _conn(context)
            db = _db(context)
            u_row = await user_row(conn, db, q.from_user.id)
            if u_row:
                prof = profile_from_row(u_row)
                if profile_has_capability(prof, "sdm") or u_row["role"] in (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL):
                    is_auth = True
        if not is_auth:
            await q.answer("Hanya Tim SDM, Petinggi, dan Staf Internal yang berhak mengakses.", show_alert=True)
            return

        conn = _conn(context)
        db = _db(context)
        parts = data.split(":")
        sub_act = parts[1]

        if sub_act != "adm_add":
            u_row = await user_row(conn, db, q.from_user.id)
            if u_row and (u_row["onboarding_step"] or "").startswith("INPUT_SOAL_ADD:"):
                await db.set_onboarding_step(conn, q.from_user.id, None)

        if sub_act == "adm_menu":
            text_res, kb = await _render_admin_soal_menu(conn, db)
            await q.answer()
            await q.edit_message_text(text_res, reply_markup=kb, parse_mode="HTML")
            return
        elif sub_act == "adm_div":
            div_id = parts[2]
            text_res, kb = await _render_admin_division_soal(div_id, conn, db)
            await q.answer()
            await q.edit_message_text(text_res, reply_markup=kb, parse_mode="HTML")
            return
        elif sub_act == "adm_add":
            div_id = parts[2]
            clean_alias = div_id[2:] if div_id.startswith("d_") else div_id
            div_lbl = get_division_label(div_id)
            await db.set_onboarding_step(conn, q.from_user.id, f"INPUT_SOAL_ADD:{div_id}")
            cancel_kb = InlineKeyboardMarkup([[InlineKeyboardButton("❌ Batal", callback_data=f"soal:adm_div:{div_id}")]])
            await q.answer()
            await q.edit_message_text(
                f"➕ <b>Tambah Soal Baru — {html.escape(div_lbl)}</b>\n"
                f"🔑 <b>ID Divisi:</b> <code>{clean_alias}</code>\n\n"
                "• <b>Jika di Private Chat (DM):</b> Ketik teks pertanyaan dan langsung kirim ke bot.\n"
                "• <b>Jika di Grup:</b> Anda juga bisa langsung mengetik perintah cepat:\n"
                f"<code>/tambah_soal {clean_alias} &lt;teks pertanyaan&gt;</code>",
                reply_markup=cancel_kb,
                parse_mode="HTML"
            )
            return
        elif sub_act == "adm_del_menu":
            div_id = parts[2]
            questions = await db.get_charyarthi_questions(conn, div_id)
            div_lbl = get_division_label(div_id)
            if not questions:
                await q.answer("Belum ada soal untuk divisi ini.", show_alert=True)
                return
            btn_rows = []
            cur_r = []
            for q_it in questions:
                cur_r.append(InlineKeyboardButton(f"❌ Soal {q_it['question_order']}", callback_data=f"soal:adm_del_do:{div_id}:{q_it['id']}"))
                if len(cur_r) == 2:
                    btn_rows.append(cur_r)
                    cur_r = []
            if cur_r:
                btn_rows.append(cur_r)
            btn_rows.append([InlineKeyboardButton("🔙 Batal & Kembali", callback_data=f"soal:adm_div:{div_id}")])
            await q.answer()
            await q.edit_message_text(
                f"🗑️ <b>Hapus Soal — {html.escape(div_lbl)}</b>\n\n"
                "Pilih nomor soal yang ingin Anda hapus:",
                reply_markup=InlineKeyboardMarkup(btn_rows),
                parse_mode="HTML"
            )
            return
        elif sub_act == "adm_del_do":
            div_id = parts[2]
            qid = int(parts[3])
            await db.delete_charyarthi_question(conn, qid)
            await q.answer("Soal berhasil dihapus!", show_alert=True)
            text_res, kb = await _render_admin_division_soal(div_id, conn, db)
            await q.edit_message_text(text_res, reply_markup=kb, parse_mode="HTML")
            return
        elif sub_act == "adm_reset":
            div_id = parts[2]
            await db.clear_charyarthi_questions(conn, div_id)
            await q.answer("Seluruh soal divisi dikosongkan!", show_alert=True)
            text_res, kb = await _render_admin_division_soal(div_id, conn, db)
            await q.edit_message_text(text_res, reply_markup=kb, parse_mode="HTML")
            return
        elif sub_act == "adm_close":
            await q.answer("Ditutup.")
            try:
                await q.delete_message()
            except Exception:
                pass
            return

    if data.startswith("setcharyarthi:"):
        chat_id = q.message.chat_id if q.message else None
        is_auth = is_admin_elevated(q.from_user.id) or (PETINGGI_GID and chat_id == PETINGGI_GID)
        if not is_auth:
            await q.answer("Hanya admin atau owner yang berhak mengubah pengaturan.", show_alert=True)
            return

        parts = data.split(":")
        subaction = parts[1]
        conn = _conn(context)
        db = _db(context)

        if subaction == "close":
            is_open = await is_charyarthi_oprec_open(db, conn)
            active_divs = await get_active_charyarthi_divisions(db, conn)
            
            summary = "⚙️ <b>Pengaturan Tersimpan</b>\n\n"
            summary += f"<b>Status Pendaftaran:</b> {'✅ DIBUKA' if is_open else '❌ DITUTUP'}\n\n"
            summary += "<b>Divisi yang Aktif:</b>\n"
            if not active_divs:
                summary += "- (Tidak ada)\n"
            else:
                for did, lbl in active_divs:
                    summary += f"- {lbl}\n"
            try:
                await q.edit_message_text(summary, parse_mode="HTML")
            except Exception:
                pass
            await q.answer("Pengaturan disimpan.")
            return

        if subaction == "master":
            new_val = parts[2]
            await db.set_setting(conn, "charyarthi_oprec_open", new_val)
            await q.answer(f"Status pendaftaran diubah menjadi {'DIBUKA' if new_val == '1' else 'DITUTUP'}.")

        elif subaction == "div":
            div_id = parts[2]
            new_val = parts[3]
            await db.set_setting(conn, f"charyarthi_div_{div_id}", new_val)
            lbl = get_division_label(div_id)
            await q.answer(f"Divisi '{lbl}' {'diaktifkan' if new_val == '1' else 'dinonaktifkan'}.")

        elif subaction == "bulk":
            bulk_val = parts[2]
            all_divs = get_charyarthi_divisions()
            for div_id, _ in all_divs:
                await db.set_setting(conn, f"charyarthi_div_{div_id}", bulk_val)
            await q.answer(f"Semua divisi {'diaktifkan' if bulk_val == '1' else 'dinonaktifkan'}.")

        new_markup = await build_charyarthi_settings_keyboard(db, conn)
        try:
            await q.edit_message_reply_markup(reply_markup=new_markup)
        except Exception:
            pass
        return

    if data.startswith("orreset:"):
        # Owner-only safety gate.
        if not is_owner(q.from_user.id):
            await q.answer("Tidak diizinkan.", show_alert=True)
            return

        parts = data.split(":")
        # Supported:
        # - orreset:act:<SCOPE>
        # - orreset:pick_user:<UID>
        # - orreset:pick_class:<CLASS_ID>
        # - orreset:do:<ACTION>
        # - orreset:do_user:<SCOPE>:<UID>
        # - orreset:cancel
        if len(parts) >= 2 and parts[1] == "cancel":
            context.user_data.pop(ORRESET_SCOPE_KEY, None)
            await q.edit_message_text("Dibatalkan.")
            return

        if len(parts) >= 3 and parts[1] == "back" and parts[2] == "root":
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "✅ Semua (tanpa users)",
                            callback_data="orreset:act:ALL"[:64],
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "🧾 Presensi: semua",
                            callback_data="orreset:act:ATT_ALL"[:64],
                        ),
                        InlineKeyboardButton(
                            "🆔 Presensi: per id",
                            callback_data="orreset:act:ATT_SESSION"[:64],
                        )
                    ],
                    [
                        InlineKeyboardButton(
                            "💳 Agra: semua",
                            callback_data="orreset:act:AGRA_ALL"[:64],
                        ),
                        InlineKeyboardButton(
                            "👤 Agra: per user",
                            callback_data="orreset:act:AGRA_USER"[:64],
                        ),
                    ],
                    [
                        InlineKeyboardButton(
                            "🧩 Audit log: semua",
                            callback_data="orreset:act:AUD_ALL"[:64],
                        ),
                        InlineKeyboardButton(
                            "🧾 Requests: semua",
                            callback_data="orreset:act:REQ_ALL"[:64],
                        ),
                    ],
                    [
                        InlineKeyboardButton(
                            "📝 Tugas: semua",
                            callback_data="orreset:act:TASK_ALL"[:64],
                        ),
                    ],
                    [
                        InlineKeyboardButton(
                            "🧼 Reset semua user (kecuali env)",
                            callback_data="orreset:act:USER_ALL_EXCEPT_ENV"[:64],
                        ),
                        InlineKeyboardButton(
                            "♻️ Reset semua data per user",
                            callback_data="orreset:act:USER_ALL"[:64],
                        ),
                    ],
                    [InlineKeyboardButton("❌ Cancel", callback_data="orreset:cancel"[:64])],
                ]
            )
            context.user_data.pop(ORRESET_SCOPE_KEY, None)
            await q.edit_message_text(
                "Menu reset data (owner). Pilih varian, lalu konfirmasi untuk menghapus data.",
                reply_markup=kb,
            )
            return

        if len(parts) >= 3 and parts[1] == "act":
            scope = parts[2]
            conn = _conn(context)
            db = _db(context)

            if scope == "USER_ALL":
                context.user_data.pop(ORRESET_SCOPE_KEY, None)
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("⬅️ Back", callback_data="orreset:back:root"[:64])]
                ])
                await q.edit_message_text(
                    "Untuk mereset semua data per user, gunakan perintah:\n<code>/orreset_user &lt;id_atau_username&gt;</code>",
                    reply_markup=kb,
                )
                return

            if scope == "AGRA_USER":
                context.user_data.pop(ORRESET_SCOPE_KEY, None)
                kb = InlineKeyboardMarkup([
                    [InlineKeyboardButton("⬅️ Back", callback_data="orreset:back:root"[:64])]
                ])
                await q.edit_message_text(
                    "Untuk mereset agra per user, gunakan perintah:\n<code>/orreset_agra &lt;id_atau_username&gt;</code>",
                    reply_markup=kb,
                )
                return

            if scope == "ATT_SESSION":
                context.user_data[ORRESET_SCOPE_KEY] = scope
                page = int(parts[3]) if len(parts) >= 4 else 0
                limit = 10
                offset = page * limit
                cur = await conn.execute(
                    """
                    SELECT
                        s.id,
                        s.class_id,
                        s.opened_at,
                        s.opened_by,
                        u.profile_json AS opener_profile_json,
                        u.first_name AS opener_first,
                        u.last_name AS opener_last
                    FROM attendance_sessions s
                    LEFT JOIN users u ON u.telegram_id = s.opened_by
                    ORDER BY s.id DESC
                    LIMIT ? OFFSET ?
                    """,
                    (limit + 1, offset),
                )
                sessions = await cur.fetchall()
                if not sessions and page == 0:
                    await q.edit_message_text("Belum ada sesi presensi.")
                    return

                has_next = len(sessions) > limit
                sessions = sessions[:limit]

                kb: list[list[InlineKeyboardButton]] = []
                row: list[InlineKeyboardButton] = []
                for s in sessions:
                    cid = s["class_id"]
                    lab = cid
                    for item in CHOICES.get("classes", []):
                        if item.get("id") == cid:
                            lab = str(item.get("label", cid))
                            break
                    sid = int(s["id"])
                    text = f"#{sid} {lab}"[:35]
                    row.append(
                        InlineKeyboardButton(
                            text,
                            callback_data=f"orreset:pick_session:{sid}"[:64],
                        )
                    )
                    if len(row) == 2:
                        kb.append(row)
                        row = []
                if row:
                    kb.append(row)
                    
                nav_row = []
                if page > 0:
                    nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"orreset:act:ATT_SESSION:{page-1}"[:64]))
                if has_next:
                    nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"orreset:act:ATT_SESSION:{page+1}"[:64]))
                if nav_row:
                    kb.append(nav_row)

                kb.append(
                    [
                        InlineKeyboardButton("⬅️ Back", callback_data="orreset:back:root"[:64]),
                        InlineKeyboardButton("❌ Cancel", callback_data="orreset:cancel"[:64]),
                    ]
                )

                await q.edit_message_text(
                    f"Pilih sesi presensi untuk di-reset (Hal {page+1}):",
                    reply_markup=InlineKeyboardMarkup(kb),
                )
                return

            if scope == "ATT_CLASS":
                context.user_data[ORRESET_SCOPE_KEY] = scope
                page = int(parts[3]) if len(parts) >= 4 else 0
                limit = 10
                offset = page * limit
                
                # Pilih matkul.
                all_classes = CHOICES.get("classes", [])
                has_next = len(all_classes) > offset + limit
                classes_page = all_classes[offset:offset + limit]

                kb = []
                row: list[InlineKeyboardButton] = []
                for item in classes_page:
                    cid = item.get("id", "")
                    lab = str(item.get("label", cid))
                    row.append(
                        InlineKeyboardButton(
                            lab[:30],
                            callback_data=f"orreset:pick_class:{cid}"[:64],
                        )
                    )
                    if len(row) == 2:
                        kb.append(row)
                        row = []
                if row:
                    kb.append(row)
                    
                nav_row = []
                if page > 0:
                    nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"orreset:act:ATT_CLASS:{page-1}"[:64]))
                if has_next:
                    nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"orreset:act:ATT_CLASS:{page+1}"[:64]))
                if nav_row:
                    kb.append(nav_row)

                kb.append(
                    [
                        InlineKeyboardButton("⬅️ Back", callback_data="orreset:back:root"[:64]),
                        InlineKeyboardButton("❌ Cancel", callback_data="orreset:cancel"[:64]),
                    ]
                )
                await q.edit_message_text(
                    f"Pilih matkul untuk reset presensi (Hal {page+1}):",
                    reply_markup=InlineKeyboardMarkup(kb),
                )
                return

            # Non-user action: langsung konfirmasi.
            action_label = scope.replace("_", " ").title()
            detail = (
                "Ini akan menghapus data operasional dari database (users tidak ikut terhapus)."
            )
            if scope == "USER_ALL_EXCEPT_ENV":
                detail = (
                    "Ini akan reset profil & <code>onboarding_step</code> semua user "
                    "(kecuali OWNER/ADMIN dari .env), jadi bisa /lengkapi lagi. "
                    "Data <code>seen</code> tetap dipertahankan."
                )
            elif scope == "ACADEMIC_PERIOD":
                detail = (
                    "⚠️ <b>TINDAKAN BESAR!</b>\n"
                    "1. SKS semua Student/BEM akan 'dibekukan' (diakumulasi).\n"
                    "2. Role mereka akan di-reset ke <b>public</b> (harus daftar ulang).\n"
                    "3. Pilihan Matkul, UKM, Fakultas, Jurusan akan dikosongkan.\n"
                    "4. Seluruh data Agra & Presensi akan <b>DIPUTUSKAN/DIHAPUS</b>."
                )
            await q.edit_message_text(
                f"Konfirmasi reset: <b>{action_label}</b>?\n\n{detail}",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ YA, HAPUS",
                                callback_data=f"orreset:do:{scope}"[:64],
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                "⬅️ Back",
                                callback_data="orreset:back:root"[:64],
                            ),
                            InlineKeyboardButton(
                                "❌ Cancel",
                                callback_data="orreset:cancel"[:64],
                            ),
                        ],
                    ]
                ),
            )
            return

        if len(parts) >= 3 and parts[1] == "pick_user":
            # scope disimpan di user_data
            scope = context.user_data.get(ORRESET_SCOPE_KEY)
            if not scope:
                await q.edit_message_text("Sesi reset tidak valid. Coba /owner_reset lagi.")
                return
            uid = int(parts[2])
            # Ambil nama untuk preview
            conn = _conn(context)
            cur = await conn.execute("SELECT role, username, first_name, last_name, profile_json FROM users WHERE telegram_id = ?", (uid,))
            r = await cur.fetchone()
            prof = json.loads(r["profile_json"] or "{}") if r else {}
            full_name = (
                prof.get("full_name")
                or (f"{r['first_name'] or ''} {r['last_name'] or ''}".strip() if r else "")
                or (f"@{r['username']}" if r and r["username"] else None)
                or str(uid)
            )
            await q.edit_message_text(
                f"Konfirmasi reset <b>{scope.replace('_',' ').title()}</b> untuk user:\n• {full_name}",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ YA, HAPUS",
                                callback_data=f"orreset:do_user:{scope}:{uid}"[:64],
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                "⬅️ Back",
                                callback_data="orreset:back:root"[:64],
                            ),
                            InlineKeyboardButton(
                                "❌ Cancel",
                                callback_data="orreset:cancel"[:64],
                            ),
                        ],
                    ]
                ),
            )
            return

        if len(parts) >= 3 and parts[1] == "pick_class":
            scope = context.user_data.get(ORRESET_SCOPE_KEY)
            if scope != "ATT_CLASS":
                await q.edit_message_text("Sesi reset tidak valid. Coba /owner_reset lagi.")
                return
            class_id = parts[2]
            class_lab = class_id
            for item in CHOICES.get("classes", []):
                if str(item.get("id")) == class_id:
                    class_lab = str(item.get("label", class_id))
                    break
            await q.edit_message_text(
                f"Konfirmasi reset <b>presensi</b> untuk matkul:\n• {class_lab} (<code>{class_id}</code>)\n\n"
                "Ini akan menghapus sesi + record presensi milik matkul tersebut.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ YA, HAPUS",
                                callback_data=f"orreset:do:{scope}:{class_id}"[:64],
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                "⬅️ Back",
                                callback_data="orreset:back:root"[:64],
                            ),
                            InlineKeyboardButton(
                                "❌ Cancel",
                                callback_data="orreset:cancel"[:64],
                            ),
                        ],
                    ]
                ),
            )
            return

        if len(parts) >= 3 and parts[1] == "pick_session":
            scope = context.user_data.get(ORRESET_SCOPE_KEY)
            if scope != "ATT_SESSION":
                await q.edit_message_text("Sesi reset tidak valid. Coba /owner_reset lagi.")
                return
            session_id = int(parts[2])

            conn = _conn(context)
            cur = await conn.execute(
                """
                SELECT
                    s.id,
                    s.class_id,
                    s.opened_by,
                    s.opened_at,
                    u.profile_json AS opener_profile_json,
                    u.first_name AS opener_first,
                    u.last_name AS opener_last,
                    u.username AS opener_username
                FROM attendance_sessions s
                LEFT JOIN users u ON u.telegram_id = s.opened_by
                WHERE s.id = ?
                """,
                (session_id,),
            )
            s = await cur.fetchone()
            if not s:
                await q.edit_message_text("Sesi tidak ditemukan.")
                return

            class_lab = s["class_id"]
            for item in CHOICES.get("classes", []):
                if item.get("id") == s["class_id"]:
                    class_lab = str(item.get("label", s["class_id"]))
                    break

            opener_name = None
            if s["opener_profile_json"]:
                try:
                    opener_json = json.loads(s["opener_profile_json"] or "{}")
                    opener_name = opener_json.get("full_name")
                except Exception:
                    opener_name = None
            if not opener_name:
                opener_name = (
                    f"{s['opener_first'] or ''} {s['opener_last'] or ''}".strip()
                    or (f"@{s['opener_username']}" if s["opener_username"] else None)
                    or str(s["opened_by"])
                )

            await q.edit_message_text(
                f"Konfirmasi reset presensi untuk sesi:\n• <code>#{session_id}</code> {class_lab}\n• oleh {opener_name}\n\n"
                "Ini akan menghapus sesi + semua record presensi pada sesi tersebut.",
                reply_markup=InlineKeyboardMarkup(
                    [
                        [
                            InlineKeyboardButton(
                                "✅ YA, HAPUS",
                                callback_data=f"orreset:do:{scope}:{session_id}"[:64],
                            )
                        ],
                        [
                            InlineKeyboardButton(
                                "⬅️ Back",
                                callback_data="orreset:back:root"[:64],
                            ),
                            InlineKeyboardButton(
                                "❌ Cancel",
                                callback_data="orreset:cancel"[:64],
                            ),
                        ],
                    ]
                ),
            )
            return

        if len(parts) >= 3 and parts[1] == "do":
            # Non-user do, or do with class_id (ATT_CLASS).
            conn = _conn(context)
            db = _db(context)
            scope = parts[2]
            result: object
            if scope in ("ATT_CLASS", "ATT_SESSION") and len(parts) >= 4:
                target_id = parts[3]
                if scope == "ATT_CLASS":
                    result = await db.reset_attendance_for_class(conn, target_id)
                else:
                    result = await db.reset_attendance_for_session(
                        conn, int(target_id)
                    )
            else:
                if scope == "ALL":
                    result = await db.reset_all_data_except_users(conn)
                elif scope == "ATT_ALL":
                    result = await db.reset_attendance_all(conn)
                elif scope == "AGRA_ALL":
                    result = await db.reset_agra_all(conn)
                elif scope == "USER_ALL_EXCEPT_ENV":
                    result = await db.reset_all_users_all_data_except_env(conn)
                elif scope == "REQ_ALL":
                    result = await db.reset_profile_change_requests_all(conn)
                elif scope == "TASK_ALL":
                    result = await db.reset_tasks_all(conn)
                elif scope == "AUD_ALL":
                    result = await db.reset_audit_log_all(conn)
                elif scope == "SEEN_ALL":
                    result = await db.reset_group_seen_users_all(conn)
                elif scope == "ACADEMIC_PERIOD":
                    result = await db.reset_academic_period(conn)
                else:
                    await q.edit_message_text("Scope reset tidak dikenal.")
                    return

            context.user_data.pop(ORRESET_SCOPE_KEY, None)
            if isinstance(result, dict):
                lines = [f"• {k}: <code>{v}</code>" for k, v in result.items()]
                await q.edit_message_text(
                    "<b>Reset selesai.</b>\n" + "\n".join(lines),
                )
            else:
                await q.edit_message_text(
                    f"<b>Reset selesai.</b>\n• count: <code>{result}</code>"
                )
            return

        if len(parts) >= 4 and parts[1] == "do_user":
            conn = _conn(context)
            db = _db(context)
            scope = parts[2]
            uid = int(parts[3])
            result: object
            if scope == "ATT_USER":
                result = await db.reset_attendance_for_user(conn, uid)
            elif scope == "AGRA_USER":
                result = await db.reset_agra_for_user(conn, uid)
            elif scope == "REQ_USER":
                result = await db.reset_profile_change_requests_for_user(conn, uid)
            elif scope == "AUD_USER":
                result = await db.reset_audit_log_for_user(conn, uid)
            elif scope == "SEEN_USER":
                result = await db.reset_group_seen_users_for_user(conn, uid)
            elif scope == "USER_ALL":
                result = await db.reset_user_all_data(conn, uid)
            else:
                await q.edit_message_text("Scope reset user tidak dikenal.")
                return

            context.user_data.pop(ORRESET_SCOPE_KEY, None)
            if isinstance(result, dict):
                lines = [f"• {k}: <code>{v}</code>" for k, v in result.items()]
                await q.edit_message_text(
                    "<b>Reset selesai.</b>\n" + "\n".join(lines),
                )
            else:
                await q.edit_message_text(
                    f"<b>Reset selesai.</b>\n• count: <code>{result}</code>"
                )
            return

        # Fallback: jika callback tidak match bentuk yang diharapkan.
        await q.answer("Opsi reset tidak dikenali.", show_alert=True)
        return

    if data.startswith("o:"):
        from . import attendance

        await attendance.cb_open_presensi(update, context)
        return
    if data.startswith("h:") or data.startswith("i:") or data.startswith("sh:"):
        from . import attendance

        await attendance.cb_attendance_action(update, context)
        return

    if (
        data.startswith("tb:") or data == "tgbuka" or 
        data.startswith("tsi:") or data.startswith("tdv:") or 
        data.startswith("tsv:") or data.startswith("tacc:") or 
        data.startswith("trej:")
    ):
        from . import tugas
        await tugas.cb_tugas(update, context)
        return

    conn = _conn(context)
    db = _db(context)
    uid = q.from_user.id

    if (
        data.startswith("adgo:")
        or data.startswith("adlc:")
        or data.startswith("admlc:")
        or data.startswith("admld:")
    ):
        row_ad = await user_row(conn, db, uid)
        if not row_ad or not can_approve_profile(row_ad["role"], profile_from_row(row_ad)):
            await q.answer("Tidak diizinkan.", show_alert=True)
            return

        if data.startswith("adgo:"):
            await q.answer()
            field_key = data.split(":", 1)[1]
            if field_key == "__done__":
                context.user_data.pop(ADMIN_TARGET_KEY, None)
                _multi_clear(context)
                await db.set_onboarding_step(conn, uid, None)
                await q.edit_message_text("Selesai mengedit data user.")
                return
            tid_target = context.user_data.get("admin_targets", {}).get(q.message.message_id) or context.user_data.get(ADMIN_TARGET_KEY)
            if tid_target:
                context.user_data[ADMIN_TARGET_KEY] = tid_target
            if not tid_target:
                await q.edit_message_text("Pilih user dulu: /admin_data <id/username>.")
                return
            trow = await user_row(conn, db, tid_target)
            if not trow:
                await q.edit_message_text("User tidak ditemukan.")
                return
            fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
            if not fdef:
                await q.edit_message_text("Field tidak valid.")
                return
            tprof = profile_from_row(trow)
            t_role = trow["role"] or ROLE_STUDENT
            if not field_applies_to_role(fdef, t_role, tprof):
                await q.edit_message_text(f"Field ini tidak berlaku untuk role target ({t_role}).")
                return
            if fdef.type == "text":
                await db.set_onboarding_step(conn, uid, f"ADMIN_TEXT_LC:{field_key}")
                await q.edit_message_text(
                    f"Kirim teks untuk <b>{fdef.label}</b> (user <code>{tid_target}</code>).",
                )
                return
            if fdef.type == "choice" and fdef.choices_key:
                opts = filtered_choice_items(fdef, tprof)
                if not opts:
                    opts = list(CHOICES.get(fdef.choices_key, []))
                if not opts:
                    await q.edit_message_text("Tidak ada opsi.")
                    return
                await db.set_onboarding_step(conn, uid, f"PICK_AD_LC:{field_key}")
                kb = keyboard_for_choices(
                    field_key,
                    fdef.choices_key,
                    prefix="adlc",
                    options=opts,
                )
                await q.edit_message_text(
                    f"Pilih <b>{fdef.label}</b> untuk <code>{tid_target}</code>:",
                    reply_markup=kb,
                )
                return
            if fdef.type == "multi_choice" and fdef.choices_key:
                _multi_init(context, field_key, "ad", tprof)
                sel = context.user_data[MULTI_UD_KEY]["ids"]
                opts = filtered_choice_items(fdef, tprof)
                kb = keyboard_for_multi_choices(
                    field_key,
                    fdef.choices_key,
                    sel,
                    toggle_prefix="admlc",
                    done_prefix="admld",
                    options=opts,
                )
                await db.set_onboarding_step(conn, uid, f"MULTI_AD_LC:{field_key}")
                await q.edit_message_text(
                    f"Pilih <b>{fdef.label}</b> (multi) untuk <code>{tid_target}</code>.",
                    reply_markup=kb,
                )
                return
            await q.edit_message_text("Tipe field tidak didukung.")
            return

        if data.startswith("adlc:"):
            await q.answer()
            _, field_key, choice_id = data.split(":", 2)
            tid_target = context.user_data.get("admin_targets", {}).get(q.message.message_id) or context.user_data.get(ADMIN_TARGET_KEY)
            step_row = await user_row(conn, db, uid)
            step = (step_row["onboarding_step"] or "") if step_row else ""
            if not step.startswith("PICK_AD_LC:") or step.split(":", 1)[1] != field_key:
                await q.edit_message_text("Sesi habis.")
                return
            if not tid_target:
                await q.edit_message_text("Target tidak ada.")
                return
            fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
            
            update_dict = {field_key: choice_id}
            if field_key == "position_detail":
                pos_id = resolve_highest_position_id(choice_id)
                if pos_id:
                    update_dict["position"] = pos_id
            
            await db.set_profile_partial(conn, tid_target, update_dict)
            await _revalidate_filtered_choice_fields(conn, db, tid_target)
            await db.set_onboarding_step(conn, uid, None)
            await db.add_audit(
                conn, uid, "admin_profile_set", f"target={tid_target} key={field_key}"
            )
            lab = fdef.label if fdef else field_key
            await q.edit_message_text(f"✅ {lab} untuk <code>{tid_target}</code> disimpan.")
            return

        if data.startswith("admlc:"):
            parts = data.split(":", 2)
            if len(parts) != 3:
                await q.answer()
                return
            _, field_key, choice_id = parts
            print(f"[DEBUG admlc] field: {field_key}, choice: {choice_id}")
            await q.answer()
            tid_target = context.user_data.get("admin_targets", {}).get(q.message.message_id) or context.user_data.get(ADMIN_TARGET_KEY)
            step_row = await user_row(conn, db, uid)
            step = (step_row["onboarding_step"] or "") if step_row else ""
            if not step.startswith("MULTI_AD_LC:") or step.split(":", 1)[1] != field_key:
                await q.edit_message_text("Sesi habis.")
                return
            if not tid_target:
                await q.edit_message_text("Target tidak ada.")
                return
            m = context.user_data.get(MULTI_UD_KEY)
            if not m or m.get("field") != field_key or m.get("flow") != "ad":
                await q.edit_message_text("Sesi habis.")
                return
            ids = m["ids"]
            print(f"[DEBUG admlc] BEFORE toggle ids: {ids}")
            if choice_id in ids:
                ids.discard(choice_id)
            else:
                ids.add(choice_id)
            print(f"[DEBUG admlc] AFTER toggle ids: {ids}")
            fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
            if not fdef or not fdef.choices_key:
                print("[DEBUG admlc] missing fdef or choices_key")
                return
            trow = await user_row(conn, db, tid_target)
            tprof_now = profile_from_row(trow) if trow else {}
            opts = filtered_choice_items(fdef, tprof_now)
            kb = keyboard_for_multi_choices(
                field_key,
                fdef.choices_key,
                ids,
                toggle_prefix="admlc",
                done_prefix="admld",
                options=opts,
            )
            await q.edit_message_text(
                f"Pilih <b>{fdef.label}</b> (multi) untuk <code>{tid_target}</code>.",
                reply_markup=kb,
            )
            return

        if data.startswith("admld:"):
            field_key = data.split(":", 1)[1]
            tid_target = context.user_data.get("admin_targets", {}).get(q.message.message_id) or context.user_data.get(ADMIN_TARGET_KEY)
            step_row = await user_row(conn, db, uid)
            step = (step_row["onboarding_step"] or "") if step_row else ""
            m = context.user_data.get(MULTI_UD_KEY)
            if (
                not step.startswith("MULTI_AD_LC:")
                or step.split(":", 1)[1] != field_key
                or not m
                or m.get("flow") != "ad"
                or m.get("field") != field_key
            ):
                await q.answer()
                await q.edit_message_text("Sesi habis.")
                return
            if not tid_target:
                await q.answer()
                await q.edit_message_text("Target tidak ada.")
                return
            fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
            ids_list = sorted(m["ids"])
            if fdef and fdef.required and not ids_list:
                await q.answer("Pilih minimal satu.", show_alert=True)
                return
            await q.answer()
            adm_upd: dict = {field_key: ids_list}
            if field_key == "position_detail":
                pos_id = resolve_highest_position_id(ids_list)
                if pos_id:
                    adm_upd["position"] = pos_id
            await db.set_profile_partial(conn, tid_target, adm_upd)
            await _revalidate_filtered_choice_fields(conn, db, tid_target)
            _multi_clear(context)
            await db.set_onboarding_step(conn, uid, None)
            await db.add_audit(
                conn,
                uid,
                "admin_profile_set",
                f"target={tid_target} key={field_key} multi",
            )
            lab = fdef.label if fdef else field_key
            await q.edit_message_text(
                f"✅ {lab} ({len(ids_list)} pilihan) untuk <code>{tid_target}</code> disimpan."
            )
            return

    if data.startswith("openlc:"):
        await q.answer()
        _multi_clear(context)
        field_key = data.split(":", 1)[1]
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        if not fdef or fdef.type != "choice" or not fdef.choices_key:
            await q.edit_message_text("Field tidak valid.")
            return
        row_u = await user_row(conn, db, uid)
        profile_u = profile_from_row(row_u) if row_u else {}
        if _is_lengkapi_done(profile_u):
            await q.edit_message_text("/lengkapi hanya untuk isi awal. Pakai /ubah.")
            return
        if field_key in ("major", "staff_major"):
            fac_key = "faculty" if field_key == "major" else "staff_faculty"
            prefix = "lc_fac_for_maj" if field_key == "major" else "lc_fac_for_smaj"
            step = "PICK_LC_FAC_FOR_MAJ" if field_key == "major" else "PICK_LC_FAC_FOR_SMAJ"
            fac_fdef = next((x for x in PROFILE_FIELDS if x.key == fac_key), None)
            if fac_fdef:
                opts = CHOICES.get(fac_fdef.choices_key, [])
                await q.edit_message_text(
                    f"Pilih <b>{fac_fdef.label}</b> terlebih dahulu:",
                    reply_markup=keyboard_for_choices(
                        fac_key,
                        fac_fdef.choices_key,
                        prefix=prefix,
                        options=opts,
                    ),
                )
                await db.set_onboarding_step(conn, uid, step)
                return

        opts = filtered_choice_items(fdef, profile_u)
        if not opts:
            hint = (
                f"Pilih <b>{fdef.filter_by_field}</b> dulu di /lengkapi."
                if fdef.filter_by_field
                else "Tidak ada opsi."
            )
            await q.edit_message_text(hint)
            return
        await q.edit_message_text(
            f"Pilih <b>{fdef.label}</b>:",
            reply_markup=keyboard_for_choices(
                field_key,
                fdef.choices_key,
                prefix="lc",
                options=opts,
            ),
        )
        await db.set_onboarding_step(conn, uid, f"PICK_LC:{field_key}")
        return

    if data.startswith("openlt:"):
        await q.answer()
        _multi_clear(context)
        field_key = data.split(":", 1)[1]
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        if not fdef:
            await q.edit_message_text("Field tidak valid.")
            return
        row_u = await user_row(conn, db, uid)
        profile_u = profile_from_row(row_u) if row_u else {}
        if _is_lengkapi_done(profile_u):
            try:
                await q.edit_message_text("/lengkapi hanya untuk isi awal. Pakai /ubah.")
            except Exception:
                pass
            return
        await db.set_onboarding_step(conn, uid, f"TEXT_LC:{field_key}")
        try:
            await q.edit_message_text(
                f"Kirim pesan teks untuk <b>{fdef.label}</b> (lengkapi).",
            )
        except Exception as e:
            log.warning("openlt edit_message_text error: %s", e)
        return

    if data.startswith("openec:"):
        await q.answer()
        _multi_clear(context)
        field_key = data.split(":", 1)[1]
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        if not fdef or fdef.type != "choice" or not fdef.choices_key:
            await q.edit_message_text("Field tidak valid.")
            return
        row_u = await user_row(conn, db, uid)
        profile_u = profile_from_row(row_u) if row_u else {}
        if field_key in ("major", "staff_major"):
            fac_key = "faculty" if field_key == "major" else "staff_faculty"
            prefix = "ec_fac_for_maj" if field_key == "major" else "ec_fac_for_smaj"
            step = "PICK_EC_FAC_FOR_MAJ" if field_key == "major" else "PICK_EC_FAC_FOR_SMAJ"
            fac_fdef = next((x for x in PROFILE_FIELDS if x.key == fac_key), None)
            if fac_fdef:
                opts = CHOICES.get(fac_fdef.choices_key, [])
                await q.edit_message_text(
                    f"Pilih <b>{fac_fdef.label}</b> terlebih dahulu:",
                    reply_markup=keyboard_for_choices(
                        fac_key,
                        fac_fdef.choices_key,
                        prefix=prefix,
                        options=opts,
                    ),
                )
                await db.set_onboarding_step(conn, uid, step)
                return

        opts = filtered_choice_items(fdef, profile_u)
        if not opts:
            hint = (
                f"Set <b>{fdef.filter_by_field}</b> dulu (lengkapi profil), atau tidak ada jurusan untuk fakultas ini."
                if fdef.filter_by_field
                else "Tidak ada opsi."
            )
            await q.edit_message_text(hint)
            return
        await q.edit_message_text(
            f"Pilih nilai baru <b>{fdef.label}</b> (akan diajukan):",
            reply_markup=keyboard_for_choices(
                field_key,
                fdef.choices_key,
                prefix="ec",
                options=opts,
            ),
        )
        await db.set_onboarding_step(conn, uid, f"PICK_EC:{field_key}")
        return

    if data.startswith("lc_fac_for_maj:") or data.startswith("lc_fac_for_smaj:"):
        await q.answer()
        _, _, choice_id = data.split(":", 2)
        is_staff = data.startswith("lc_fac_for_smaj:")
        expected_step = "PICK_LC_FAC_FOR_SMAJ" if is_staff else "PICK_LC_FAC_FOR_MAJ"
        fac_key = "staff_faculty" if is_staff else "faculty"
        maj_key = "staff_major" if is_staff else "major"

        step_row = await user_row(conn, db, uid)
        step = (step_row["onboarding_step"] or "") if step_row else ""
        if step != expected_step:
            await q.edit_message_text("Sesi kedaluwarsa. Buka /lengkapi lagi.", reply_markup=None)
            return
            
        await db.set_profile_partial(conn, uid, {fac_key: choice_id})
        maj_fdef = next((x for x in PROFILE_FIELDS if x.key == maj_key), None)
        row_u = await user_row(conn, db, uid)
        profile_u = profile_from_row(row_u) if row_u else {}
        opts = filtered_choice_items(maj_fdef, profile_u)
        await q.edit_message_text(
            f"Fakultas disimpan sementara.\nSekarang pilih <b>{maj_fdef.label}</b>:",
            reply_markup=keyboard_for_choices(
                maj_key,
                maj_fdef.choices_key,
                prefix="lc",
                options=opts,
            ),
        )
        await db.set_onboarding_step(conn, uid, f"PICK_LC:{maj_key}")
        return

    if data.startswith("ec_fac_for_maj:") or data.startswith("ec_fac_for_smaj:"):
        await q.answer()
        _, _, choice_id = data.split(":", 2)
        is_staff = data.startswith("ec_fac_for_smaj:")
        expected_step = "PICK_EC_FAC_FOR_SMAJ" if is_staff else "PICK_EC_FAC_FOR_MAJ"
        fac_key = "staff_faculty" if is_staff else "faculty"
        maj_key = "staff_major" if is_staff else "major"
        temp_key = "temp_ec_sfaculty" if is_staff else "temp_ec_faculty"

        step_row = await user_row(conn, db, uid)
        step = (step_row["onboarding_step"] or "") if step_row else ""
        if step != expected_step:
            await q.edit_message_text("Sesi kedaluwarsa. Buka /ubah lagi.", reply_markup=None)
            return
            
        maj_fdef = next((x for x in PROFILE_FIELDS if x.key == maj_key), None)
        row_u = await user_row(conn, db, uid)
        profile_u = profile_from_row(row_u) if row_u else {}
        profile_u[fac_key] = choice_id
        opts = filtered_choice_items(maj_fdef, profile_u)
        await q.edit_message_text(
            f"Fakultas dipilih.\nSekarang pilih <b>{maj_fdef.label}</b>:",
            reply_markup=keyboard_for_choices(
                maj_key,
                maj_fdef.choices_key,
                prefix="ec",
                options=opts,
            ),
        )
        await db.set_onboarding_step(conn, uid, f"PICK_EC:{maj_key}")
        context.user_data[temp_key] = choice_id
        return

    if data.startswith("openet:"):
        await q.answer()
        _multi_clear(context)
        field_key = data.split(":", 1)[1]
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        if not fdef:
            await q.edit_message_text("Field tidak valid.")
            return
        await db.set_onboarding_step(conn, uid, f"TEXT_EC:{field_key}")
        await q.edit_message_text(
            f"Kirim teks baru untuk <b>{fdef.label}</b> (akan diajukan ke admin).",
        )
        return

    if data.startswith("openlm:"):
        await q.answer()
        _multi_clear(context)
        field_key = data.split(":", 1)[1]
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        if not fdef or fdef.type != "multi_choice" or not fdef.choices_key:
            await q.edit_message_text("Field tidak valid.")
            return
        row = await user_row(conn, db, uid)
        profile = profile_from_row(row) if row else {}
        if _is_lengkapi_done(profile):
            await q.edit_message_text("/lengkapi hanya untuk isi awal. Pakai /ubah.")
            return
        _multi_init(context, field_key, "lc", profile)
        sel = context.user_data[MULTI_UD_KEY]["ids"]
        opts = filtered_choice_items(fdef, profile)
        kb = keyboard_for_multi_choices(
            field_key,
            fdef.choices_key,
            sel,
            toggle_prefix="mlc",
            done_prefix="mld",
            options=opts,
        )
        await db.set_onboarding_step(conn, uid, f"MULTI_LC:{field_key}")
        await q.edit_message_text(
            f"Pilih satu atau lebih <b>{fdef.label}</b> (ketuk untuk centang, lalu <b>Selesai</b>).",
            reply_markup=kb,
        )
        return

    if data.startswith("openem:"):
        await q.answer()
        _multi_clear(context)
        field_key = data.split(":", 1)[1]
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        if not fdef or fdef.type != "multi_choice" or not fdef.choices_key:
            await q.edit_message_text("Field tidak valid.")
            return
        row = await user_row(conn, db, uid)
        profile = profile_from_row(row) if row else {}
        _multi_init(context, field_key, "ec", profile)
        sel = context.user_data[MULTI_UD_KEY]["ids"]
        opts = filtered_choice_items(fdef, profile)
        kb = keyboard_for_multi_choices(
            field_key,
            fdef.choices_key,
            sel,
            toggle_prefix="mec",
            done_prefix="med",
            options=opts,
        )
        await db.set_onboarding_step(conn, uid, f"MULTI_EC:{field_key}")
        await q.edit_message_text(
            f"Pilih nilai baru <b>{fdef.label}</b>. Ajuan dikirim setelah <b>Selesai</b>.",
            reply_markup=kb,
        )
        return

    if data.startswith("mlc:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            await q.answer()
            return
        _, field_key, choice_id = parts
        print(f"[DEBUG mlc] field: {field_key}, choice: {choice_id}")
        await q.answer()
        step_row = await user_row(conn, db, uid)
        step = (step_row["onboarding_step"] or "") if step_row else ""
        if not step.startswith("MULTI_LC:") or step.split(":", 1)[1] != field_key:
            await q.edit_message_text(
                "Sesi kedaluwarsa. Buka /lengkapi lagi.", reply_markup=None
            )
            _multi_clear(context)
            return
        m = context.user_data.get(MULTI_UD_KEY)
        if not m or m.get("field") != field_key or m.get("flow") != "lc":
            await q.edit_message_text(
                "Sesi kedaluwarsa. Buka /lengkapi lagi.", reply_markup=None
            )
            _multi_clear(context)
            return
        ids: set[str] = m["ids"]
        print(f"[DEBUG mlc] BEFORE toggle ids: {ids}")
        if choice_id in ids:
            ids.discard(choice_id)
        else:
            ids.add(choice_id)
        print(f"[DEBUG mlc] AFTER toggle ids: {ids}")
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        if not fdef or not fdef.choices_key:
            print("[DEBUG mlc] missing fdef or choices_key")
            return
        row_now = await user_row(conn, db, uid)
        prof_now = profile_from_row(row_now) if row_now else {}
        opts = filtered_choice_items(fdef, prof_now)
        kb = keyboard_for_multi_choices(
            field_key,
            fdef.choices_key,
            ids,
            toggle_prefix="mlc",
            done_prefix="mld",
            options=opts,
        )
        await q.edit_message_text(
            f"Pilih satu atau lebih <b>{fdef.label}</b> (ketuk untuk centang, lalu <b>Selesai</b>).",
            reply_markup=kb,
        )
        return

    if data.startswith("mld:"):
        field_key = data.split(":", 1)[1]
        step_row = await user_row(conn, db, uid)
        step = (step_row["onboarding_step"] or "") if step_row else ""
        profile_now = profile_from_row(step_row) if step_row else {}
        m = context.user_data.get(MULTI_UD_KEY)
        if _is_lengkapi_done(profile_now):
            await q.answer()
            await q.edit_message_text(
                "/lengkapi sudah ditutup. Gunakan /ubah.", reply_markup=None
            )
            _multi_clear(context)
            return
        if not step.startswith("MULTI_LC:") or step.split(":", 1)[1] != field_key:
            await q.answer()
            await q.edit_message_text(
                "Sesi kedaluwarsa. Buka /lengkapi lagi.", reply_markup=None
            )
            _multi_clear(context)
            return
        if not m or m.get("field") != field_key or m.get("flow") != "lc":
            await q.answer()
            await q.edit_message_text(
                "Sesi kedaluwarsa. Buka /lengkapi lagi.", reply_markup=None
            )
            _multi_clear(context)
            return
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        ids_list = sorted(m["ids"])
        if fdef and fdef.required and not ids_list:
            await q.answer("Pilih minimal satu opsi.", show_alert=True)
            return
        await q.answer()
        await db.set_profile_partial(conn, uid, {field_key: ids_list})
        await _mark_lengkapi_done_if_complete(conn, db, uid)
        
        from .common import award_lengkapi_agra
        await award_lengkapi_agra(conn, db, uid, field_key, profile_now, context, q.message.chat_id)
        
        _multi_clear(context)
        await db.set_onboarding_step(conn, uid, None)
        await db.add_audit(conn, uid, "profile_direct_update", field_key)
        lab = fdef.label if fdef else field_label_for_key(field_key)
        updated_row = await user_row(conn, db, uid)
        updated_profile = profile_from_row(updated_row) if updated_row else {}
        sks_suffix = ""
        if updated_row and updated_row["role"] in (ROLE_STUDENT, ROLE_BEM):
            sks_suffix = f"\nTotal SKS saat ini: {updated_profile.get('total_sks', 0)}"
        await q.edit_message_text(
            f"✅ {lab} disimpan ({len(ids_list)} pilihan).{sks_suffix}",
            reply_markup=None,
        )
        return

    if data.startswith("mec:"):
        parts = data.split(":", 2)
        if len(parts) != 3:
            await q.answer()
            return
        _, field_key, choice_id = parts
        print(f"[DEBUG mec] field: {field_key}, choice: {choice_id}")
        await q.answer()
        step_row = await user_row(conn, db, uid)
        step = (step_row["onboarding_step"] or "") if step_row else ""
        if not step.startswith("MULTI_EC:") or step.split(":", 1)[1] != field_key:
            await q.edit_message_text(
                "Sesi kedaluwarsa. Buka /ubah lagi.", reply_markup=None
            )
            _multi_clear(context)
            return
        m = context.user_data.get(MULTI_UD_KEY)
        if not m or m.get("field") != field_key or m.get("flow") != "ec":
            await q.edit_message_text(
                "Sesi kedaluwarsa. Buka /ubah lagi.", reply_markup=None
            )
            _multi_clear(context)
            return
        ids = m["ids"]
        print(f"[DEBUG mec] BEFORE toggle ids: {ids}")
        if choice_id in ids:
            ids.discard(choice_id)
        else:
            ids.add(choice_id)
        print(f"[DEBUG mec] AFTER toggle ids: {ids}")
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        if not fdef or not fdef.choices_key:
            print("[DEBUG mec] missing fdef or choices_key")
            return
        row_now = await user_row(conn, db, uid)
        prof_now = profile_from_row(row_now) if row_now else {}
        opts = filtered_choice_items(fdef, prof_now)
        kb = keyboard_for_multi_choices(
            field_key,
            fdef.choices_key,
            ids,
            toggle_prefix="mec",
            done_prefix="med",
            options=opts,
        )
        await q.edit_message_text(
            f"Pilih nilai baru <b>{fdef.label}</b> (bisa banyak). Ajuan dikirim setelah <b>Selesai</b>.",
            reply_markup=kb,
        )
        return

    if data.startswith("med:"):
        field_key = data.split(":", 1)[1]
        step_row = await user_row(conn, db, uid)
        step = (step_row["onboarding_step"] or "") if step_row else ""
        m = context.user_data.get(MULTI_UD_KEY)
        if not step.startswith("MULTI_EC:") or step.split(":", 1)[1] != field_key:
            await q.answer()
            await q.edit_message_text(
                "Sesi kedaluwarsa. Buka /ubah lagi.", reply_markup=None
            )
            _multi_clear(context)
            return
        if not m or m.get("field") != field_key or m.get("flow") != "ec":
            await q.answer()
            await q.edit_message_text(
                "Sesi kedaluwarsa. Buka /ubah lagi.", reply_markup=None
            )
            _multi_clear(context)
            return
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        ids_list = sorted(m["ids"])
        if fdef and fdef.required and not ids_list:
            await q.answer("Pilih minimal satu opsi.", show_alert=True)
            return
        await q.answer()
        
        prof = profile_from_row(step_row) if step_row else {}
        current_ids = sorted(normalize_multi_choice_value(prof.get(field_key)))
        if current_ids == ids_list:
            await q.edit_message_text("Tidak ada perubahan yang diajukan.", reply_markup=None)
            _multi_clear(context)
            await db.set_onboarding_step(conn, uid, None)
            return

        req_multi: dict = {field_key: ids_list}
        if field_key == "position_detail":
            pos_id = resolve_highest_position_id(ids_list)
            if pos_id:
                req_multi["position"] = pos_id

        if step_row and step_row["role"] in ("owner", "admin"):
            await db.set_profile_partial(conn, uid, req_multi)
            _multi_clear(context)
            await db.set_onboarding_step(conn, uid, None)
            await db.add_audit(conn, uid, "profile_direct_update", field_key)
            lab = fdef.label if fdef else field_key
            await q.edit_message_text(f"✅ {lab} disimpan (auto-approved).", reply_markup=None)
            return

        rid = await db.add_profile_request(conn, uid, req_multi)
        _multi_clear(context)
        await db.set_onboarding_step(conn, uid, None)
        await db.add_audit(conn, uid, "profile_change_request", f"id={rid}")
        await q.edit_message_text(
            "✅ Pengajuan perubahan dikirim. Menunggu persetujuan admin.",
            reply_markup=None,
        )
        await _notify_moderators_profile(
            context, db, conn, rid, uid, req_multi
        )
        return

    if data.startswith("lc:"):
        await q.answer()
        _, field_key, choice_id = data.split(":", 2)
        step_row = await user_row(conn, db, uid)
        step = (step_row["onboarding_step"] or "") if step_row else ""
        profile_now = profile_from_row(step_row) if step_row else {}
        if _is_lengkapi_done(profile_now):
            await q.edit_message_text(
                "/lengkapi sudah ditutup. Gunakan /ubah.", reply_markup=None
            )
            return
        if not step.startswith("PICK_LC:") or step.split(":", 1)[1] != field_key:
            await q.edit_message_text(
                "Sesi kedaluwarsa. Buka /lengkapi lagi.", reply_markup=None
            )
            return
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        prof_before = profile_from_row(step_row) if step_row else {}
        if fdef and fdef.filter_by_field and not is_choice_allowed_for_profile(
            fdef, prof_before, choice_id
        ):
            await q.edit_message_text(
                "Pilihan tidak cocok dengan data profil (mis. fakultas). Buka /lengkapi lagi.",
                reply_markup=None,
            )
            return
        update_dict = {field_key: choice_id}
        if field_key == "position_detail":
            pos_id = resolve_highest_position_id(choice_id)
            if pos_id:
                update_dict["position"] = pos_id
        
        await db.set_profile_partial(conn, uid, update_dict)
        await _mark_lengkapi_done_if_complete(conn, db, uid)
        
        from .common import award_lengkapi_agra
        await award_lengkapi_agra(conn, db, uid, field_key, prof_before, context, q.message.chat_id)
        
        await _revalidate_filtered_choice_fields(conn, db, uid)
        await db.set_onboarding_step(conn, uid, None)
        await db.add_audit(conn, uid, "profile_direct_update", field_key)
        lab = fdef.label if fdef else field_label_for_key(field_key)
        updated_row = await user_row(conn, db, uid)
        updated_profile = profile_from_row(updated_row) if updated_row else {}
        sks_suffix = ""
        if updated_row and updated_row["role"] in (ROLE_STUDENT, ROLE_BEM):
            sks_suffix = f"\nTotal SKS saat ini: {updated_profile.get('total_sks', 0)}"
        await q.edit_message_text(
            f"✅ {lab} disimpan.{sks_suffix}", reply_markup=None
        )
        return

    if data.startswith("ec:"):
        await q.answer()
        _, field_key, choice_id = data.split(":", 2)
        step_row = await user_row(conn, db, uid)
        step = (step_row["onboarding_step"] or "") if step_row else ""
        if not step.startswith("PICK_EC:") or step.split(":", 1)[1] != field_key:
            await q.edit_message_text(
                "Sesi kedaluwarsa. Buka /ubah lagi.", reply_markup=None
            )
            return
        fdef = next((x for x in PROFILE_FIELDS if x.key == field_key), None)
        prof_before = profile_from_row(step_row) if step_row else {}
        if field_key == "major" and "temp_ec_faculty" in context.user_data:
            prof_before["faculty"] = context.user_data["temp_ec_faculty"]
        elif field_key == "staff_major" and "temp_ec_sfaculty" in context.user_data:
            prof_before["staff_faculty"] = context.user_data["temp_ec_sfaculty"]

        if fdef and fdef.filter_by_field and not is_choice_allowed_for_profile(
            fdef, prof_before, choice_id
        ):
            await q.edit_message_text(
                "Pilihan tidak valid untuk fakultas kamu saat ini. Perbarui fakultas dulu jika perlu.",
                reply_markup=None,
            )
            return
        req_dict = {field_key: choice_id}
        if field_key == "major" and "temp_ec_faculty" in context.user_data:
            req_dict["faculty"] = context.user_data.pop("temp_ec_faculty")
        elif field_key == "staff_major" and "temp_ec_sfaculty" in context.user_data:
            req_dict["staff_faculty"] = context.user_data.pop("temp_ec_sfaculty")

        if field_key == "position_detail":
            pos_id = resolve_highest_position_id(choice_id)
            if pos_id:
                req_dict["position"] = pos_id

        prof = profile_from_row(step_row) if step_row else {}
        if prof.get(field_key) == choice_id:
            await q.edit_message_text("Tidak ada perubahan yang diajukan.", reply_markup=None)
            await db.set_onboarding_step(conn, uid, None)
            return

        if step_row and step_row["role"] in ("owner", "admin"):
            await db.set_profile_partial(conn, uid, req_dict)
            await db.set_onboarding_step(conn, uid, None)
            await db.add_audit(conn, uid, "profile_direct_update", field_key)
            lab = fdef.label if fdef else field_key
            await q.edit_message_text(f"✅ {lab} disimpan (auto-approved).", reply_markup=None)
            return

        rid = await db.add_profile_request(conn, uid, req_dict)
        await db.set_onboarding_step(conn, uid, None)
        await db.add_audit(conn, uid, "profile_change_request", f"id={rid}")
        await q.edit_message_text(
            "✅ Pengajuan perubahan dikirim. Menunggu persetujuan admin.",
            reply_markup=None,
        )
        await _notify_moderators_profile(context, db, conn, rid, uid, {field_key: choice_id})
        return

    if data.startswith("a:"):
        parts = data.split(":")
        if len(parts) != 3:
            await q.answer()
            return
        _, rid_s, dec = parts
        try:
            rid_int = int(rid_s)
        except ValueError:
            await q.answer("ID permintaan tidak valid.", show_alert=True)
            return
        row_u = await user_row(conn, db, uid)
        if not row_u or not can_approve_profile(row_u["role"], profile_from_row(row_u)):
            await q.answer()
            await q.edit_message_text("Tidak diizinkan.")
            return

        req = await db.get_profile_request(conn, rid_int)
        if not req:
            await q.answer()
            await q.edit_message_text("Permintaan tidak tersedia.")
            return

        if uid == req["telegram_id"] and row_u["role"] != ROLE_OWNER:
            await q.answer("❌ Anda tidak dapat memproses pengajuan profil Anda sendiri.", show_alert=True)
            return

        await q.answer()
        fallback_base = q.message.text or f"Pengajuan #{rid_s}"
        ok, tid, proposed = await db.resolve_profile_request(
            conn, rid_int, approve=(dec == "1"), decided_by=uid
        )
        if not ok:
            if req["status"] in ("approved", "rejected"):
                decided_by_row = await user_row(conn, db, int(req["decided_by"] or 0))
                decided_by_name = _display_name_from_row(decided_by_row)
                final_status = "disetujui" if req["status"] == "approved" else "ditolak"
                broadcast_ok = await _broadcast_profile_request_status(
                    context,
                    db,
                    conn,
                    rid_int,
                    status=final_status,
                    decided_by_name=decided_by_name,
                    fallback_base_text=fallback_base,
                )
                if not broadcast_ok:
                    original_text = q.message.text or f"Pengajuan #{rid_s}"
                    await q.edit_message_text(
                        _profile_request_status_text(
                            original_text,
                            status=final_status,
                            decided_by_name=decided_by_name,
                        )
                    )
                return
            await q.edit_message_text("Permintaan tidak tersedia.")
            return
        await db.add_audit(
            conn,
            uid,
            "profile_request_decided",
            f"id={rid_s} approve={dec} target={tid}",
        )
        status = "disetujui" if dec == "1" else "ditolak"
        decided_by_name = _display_name_from_row(row_u)
        broadcast_ok = await _broadcast_profile_request_status(
            context,
            db,
            conn,
            rid_int,
            status=status,
            decided_by_name=decided_by_name,
            fallback_base_text=fallback_base,
        )
        if not broadcast_ok:
            original_text = q.message.text or f"Pengajuan #{rid_s}"
            await q.edit_message_text(
                _profile_request_status_text(
                    original_text,
                    status=status,
                    decided_by_name=decided_by_name,
                )
            )
        if tid and dec == "1":
            await _revalidate_filtered_choice_fields(conn, db, tid)
        if tid:
            try:
                await context.bot.send_message(
                    chat_id=tid,
                    text=f"Perubahan profil kamu <b>{status}</b>.",
                )
            except Exception as e:
                log.warning("notify user fail: %s", e)
        if tid and dec == "1":
            try:
                nu = await user_row(conn, db, tid)
                prof_nu = profile_from_row(nu) if nu else {}
                if nu and "faculty" in proposed and not prof_nu.get("major"):
                    await context.bot.send_message(
                        chat_id=tid,
                        text=(
                            "Jurusan telah dikosongkan secara otomatis karena baru saja mengganti fakultas. "
                            "Silakan lengkapi profil menggunakan /lengkapi atau /ubah."
                        ),
                    )
            except Exception as e:
                log.warning("notify dependent clear: %s", e)
        return

    # Fallback to prevent infinite button loading spinners on unhandled callbacks
    try:
        await q.answer()
    except Exception:
        pass


async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    uid = update.effective_user.id
    await db.set_onboarding_step(conn, uid, None)
    if context.user_data is not None:
        context.user_data.pop("temp_ans_q", None)
        context.user_data.pop("temp_ec_faculty", None)
        context.user_data.pop("temp_ec_sfaculty", None)
        context.user_data.pop(ADMIN_TARGET_KEY, None)
        context.user_data.pop(MULTI_UD_KEY, None)
        context.user_data.pop("trigger_draft", None)
        context.user_data.pop("tugas_submission", None)
        context.user_data.pop("manos_message", None)
    await update.message.reply_text("Aksi dibatalkan. Ketik /start untuk kembali ke menu utama.")


async def _notify_moderators_profile(
    context, db, conn, request_id: int, proposer_id: int, proposed: dict
) -> None:
    mods = await moderator_chat_ids(db, conn)
    proposer = await user_row(conn, db, proposer_id)
    un = proposer["username"] if proposer else ""
    current_profile = profile_from_row(proposer) if proposer else {}
    before_subset = {k: current_profile.get(k) for k in proposed.keys()}
    before_preview = json.dumps(before_subset, ensure_ascii=False)[:200]
    preview = json.dumps(proposed, ensure_ascii=False)[:200]
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Setujui", callback_data=f"a:{request_id}:1"[:32]
                ),
                InlineKeyboardButton(
                    "❌ Tolak", callback_data=f"a:{request_id}:0"[:32]
                ),
            ]
        ]
    )
    text = (
        f"📩 Pengajuan ubah profil #{request_id}\n"
        f"Dari: <code>{proposer_id}</code> @{un}\n"
        f"Data awal: <code>{html.escape(before_preview)}</code>\n"
        f"Usulan: <code>{html.escape(preview)}</code>"
    )
    await db.set_profile_request_moderator_prompt(conn, request_id, text)
    for mid in mods:
        if mid == proposer_id:
            continue
        try:
            sent = await context.bot.send_message(
                chat_id=mid, text=text, reply_markup=kb
            )
            await db.register_profile_request_mod_message(
                conn, request_id, mid, sent.message_id
            )
        except Exception as e:
            log.warning("mod notify %s: %s", mid, e)


async def cmd_add(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    actor = update.effective_user.id
    row = await user_row(conn, db, actor)
    if not row or not can_manage_agra(row["role"], profile_from_row(row)):
        await update.message.reply_text("Kamu tidak punya akses menambah Agra.")
        return

    parsed = parse_add_command(update.message)
    # CATATAN: Nominal negatif (misal -50) sengaja DIIZINKAN pada /add
    # untuk memfasilitasi pengurangan agra / denda oleh pengelola agra (ROLE_ADMIN / OWNER / BEM).
    if not parsed:
        await update.message.reply_text(
            "Format: <code>/add &lt;angka&gt; @user … | &lt;deskripsi&gt;</code> atau reply pesan user lalu "
            "<code>/add &lt;angka&gt; | &lt;deskripsi&gt;</code>",
        )
        return

    extra_ids = await db.find_ids_by_usernames(conn, parsed.mention_usernames)
    targets = set(parsed.target_ids) | set(extra_ids)
    
    if parsed.target_role:
        from bot.database import ROLES_ORDER
        if parsed.target_role in ROLES_ORDER:
            cur = await conn.execute("SELECT telegram_id FROM users WHERE role = ?", (parsed.target_role,))
            role_users = await cur.fetchall()
            targets |= {r["telegram_id"] for r in role_users}
        else:
            await update.message.reply_text(f"Role '{parsed.target_role}' tidak valid. Role yang tersedia: {', '.join(ROLES_ORDER)}")
            return

    if not targets:
        await update.message.reply_text(
            "Sebutkan user dengan @mention, text mention, role yang valid (e.g. internal, student), atau reply pesannya."
        )
        return

    chat_id = update.message.chat_id
    mid = update.message.message_id
    lines = []
    for tid in sorted(targets):
        urow = await user_row(conn, db, tid)
        if not urow:
            uname = "(tanpa username)"
            try:
                chat = await context.bot.get_chat(tid)
                if chat.username:
                    uname = f"@{chat.username}"
            except Exception:
                pass
            lines.append(f"• {uname} belum /start — dilewati.")
            continue
        await db.add_agra(
            conn,
            target_id=tid,
            actor_id=actor,
            amount=parsed.amount,
            description=parsed.description,
            chat_id=chat_id,
            message_id=mid,
        )
        new_total = await db.agra_total(conn, tid)
        prof = profile_from_row(urow)
        full_name = html.escape(str(
            prof.get("full_name")
            or f"{urow['first_name'] or ''} {urow['last_name'] or ''}".strip()
            or (f"@{urow['username']}" if urow["username"] else str(tid))
        ))
        lines.append(f"→ {full_name}") # (total {new_total})
        try:
            desc_text = f"\nKeterangan: {html.escape(str(parsed.description))}" if parsed.description else ""
            await context.bot.send_message(
                chat_id=tid,
                text=f"Kamu menerima <b>{parsed.amount}</b> Agra.{desc_text}",
            )
        except Exception:
            pass

    await db.add_audit(conn, actor, "agra_add", f"targets={targets} amount={parsed.amount}")
    summary = "\n".join(lines)
    await update.message.reply_text(
        f"✅ <b>{parsed.amount} Agra</b> berhasil dicatat.\n\nPenerima:\n{summary}",
    )


async def cmd_transfer(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    actor = update.effective_user.id
    row = await user_row(conn, db, actor)
    if not row:
        await update.message.reply_text("Ketik /start dulu.")
        return

    parsed = parse_add_command(update.message)
    if not parsed:
        await update.message.reply_text(
            "Format: <code>/transfer &lt;angka&gt; @user … | &lt;deskripsi&gt;</code>",
        )
        return

    if parsed.amount <= 0:
        await update.message.reply_text("Nominal transfer harus lebih besar dari 0.")
        return

    extra_ids = await db.find_ids_by_usernames(conn, parsed.mention_usernames)
    targets = set(parsed.target_ids) | set(extra_ids)
    if not targets:
        await update.message.reply_text("Sebutkan user dengan @mention atau text mention.")
        return
        
    if actor in targets:
        await update.message.reply_text("Tidak bisa transfer ke diri sendiri.")
        return

    total_cost = parsed.amount * len(targets)
    chat_id = update.message.chat_id
    mid = update.message.message_id
    
    # ATOMIC DEDUCTION (Fix TOCTOU Race Condition)
    deducted = await db.deduct_agra_if_sufficient(
        conn,
        target_id=actor,
        actor_id=actor,
        amount=total_cost,
        description=f"Transfer masal ke {len(targets)} user",
        chat_id=chat_id,
        message_id=mid,
    )
    if not deducted:
        current_agra = await db.agra_total(conn, actor)
        await update.message.reply_text(f"Agra tidak cukup (atau transaksi bentrok). Saldo kamu: {current_agra}, butuh: {total_cost}.")
        return

    lines = []
    success_count = 0
    
    actor_prof = profile_from_row(row)
    actor_full_name = html.escape(str(actor_prof.get("full_name") or f"{row['first_name'] or ''} {row['last_name'] or ''}".strip() or (f"@{row['username']}" if row["username"] else "User")))
    
    for tid in sorted(targets):
        urow = await user_row(conn, db, tid)
        if not urow:
            lines.append(f"• User ID <code>{tid}</code> belum /start — dilewati.")
            # Refund partial if user not found (since we deducted in bulk)
            await db.add_agra(
                conn, target_id=actor, actor_id=actor, amount=parsed.amount,
                description=f"Refund transfer gagal ke {tid}", chat_id=chat_id, message_id=mid
            )
            continue
            
        prof = profile_from_row(urow)
        target_full_name = html.escape(str(prof.get("full_name") or f"{urow['first_name'] or ''} {urow['last_name'] or ''}".strip() or (f"@{urow['username']}" if urow["username"] else "User")))
            
        desc = html.escape(str(parsed.description or "Transfer Agra"))
        
        # Add to target
        await db.add_agra(
            conn,
            target_id=tid,
            actor_id=actor,
            amount=parsed.amount,
            description=f"Transfer dari {actor_full_name}: {desc}",
            chat_id=chat_id,
            message_id=mid,
        )
        
        lines.append(f"→ {target_full_name}")
        success_count += 1
        try:
            await context.bot.send_message(
                chat_id=tid,
                text=f"Kamu menerima transfer <b>{parsed.amount}</b> Agra.\nKeterangan: {desc}",
            )
        except Exception:
            pass

    if success_count > 0:
        await db.add_audit(conn, actor, "agra_transfer", f"targets={targets} amount={parsed.amount}")
        
    summary = "\n".join(lines)
    await update.message.reply_text(
        f"✅ Transfer <b>{parsed.amount} Agra</b> berhasil ke {success_count} orang.\n\nPenerima:\n{summary}",
    )


async def cmd_agralog(
    update: Update, context: ContextTypes.DEFAULT_TYPE, *, from_log_cmd: bool = False
) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    uid = update.effective_user.id
    row = await user_row(conn, db, uid)
    if not row:
        await update.message.reply_text("Ketik /start dulu.")
        return
        
    is_from_log_cmd = from_log_cmd
    is_global = False
    target_uid = uid
    title_suffix = "Kamu"
    
    if is_from_log_cmd:
        if row["role"] not in (ROLE_OWNER, ROLE_ADMIN):
            await update.message.reply_text("Hanya admin/owner yang bisa melihat log Agra global/spesifik.")
            return
            
        if not context.args:
            is_global = True
        elif context.args[0].startswith("@"):
            username = context.args[0].lstrip("@")
            target_ids = await db.find_ids_by_usernames(conn, [username])
            if not target_ids:
                await update.message.reply_text(f"User {html.escape(str(context.args[0]))} tidak ditemukan.")
                return
            target_uid = target_ids[0]
            title_suffix = context.args[0]
        elif context.args[0].isdigit():
            target_uid = int(context.args[0])
            title_suffix = f"ID {target_uid}"
        else:
            await update.message.reply_text("Format tidak valid. Gunakan /log agra atau /log agra @username.")
            return
    else:
        if context.args:
            await update.message.reply_text("Perintah /agra log hanya untuk riwayat pribadi. Gunakan /log agra untuk admin.")
            return
    
    if is_global:
        logs = await db.agra_report(conn, limit=20)
        title = "📜 <b>Global Agra Log (20 Terbaru)</b>"
    else:
        logs = await db.agra_report_user(conn, target_uid, limit=20)
        title = f"📜 <b>Log Agra {title_suffix} (20 Terbaru)</b>"
        
    if not logs:
        await update.message.reply_text(f"{title}\n\nBelum ada transaksi.")
        return
        
    lines = [title, ""]
    for r in logs:
        dt = format_local_time(r["created_at"])
        amt = r["amount"]
        sign = "+" if amt > 0 else ""
        t_name = r["target_first"] or r["target_username"] or "User"
        name_esc = html.escape(str(t_name))
        desc_esc = html.escape(str(r["description"] or ""))
        
        if is_global:
            lines.append(f"<code>{dt}</code> | {name_esc} | <b>{sign}{amt}</b> | <i>{desc_esc}</i>")
        else:
            lines.append(f"<b>{sign}{amt}</b> | <i>{desc_esc}</i>")
                
    buf = []
    char_count = 0
    for l in lines:
        if char_count + len(l) + 1 > 3800:
            buf.append("<i>...(terpotong karena terlalu panjang)</i>")
            break
        buf.append(l)
        char_count += len(l) + 1
    await update.message.reply_text("\n".join(buf), parse_mode="HTML")




async def cmd_admin_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    actor = update.effective_user.id
    row = await user_row(conn, db, actor)
    if not row or not can_approve_profile(row["role"], profile_from_row(row)):
        await update.message.reply_text("Hanya admin atau owner.")
        return
    msg = update.message
    parts = (msg.text or "").split()
    target_tid: int | None = None

    if len(parts) >= 2:
        token = parts[1].strip()
        if token.isdigit():
            if len(token) < 8:
                cur = await conn.execute("SELECT telegram_id FROM users ORDER BY created_at ASC, telegram_id ASC LIMIT 1 OFFSET ?", (int(token)-1,))
                rkr = await cur.fetchone()
                if not rkr:
                    await update.message.reply_text("User dengan No. ID tsb tidak ditemukan.")
                    return
                target_tid = rkr["telegram_id"]
            else:
                target_tid = int(token)
        else:
            ids = await db.find_ids_by_usernames(conn, [token])
            if not ids:
                await update.message.reply_text("User tidak ditemukan.")
                return
            target_tid = ids[0]
    elif msg.reply_to_message and msg.reply_to_message.from_user:
        target_tid = msg.reply_to_message.from_user.id

    if not target_tid:
        await update.message.reply_text(
            "Balas pesan user yang ingin diedit, atau:\n"
            "<code>/admin_data &lt;telegram_id/username/no_id&gt;</code>",
        )
        return
    trow = await user_row(conn, db, target_tid)
    if not trow:
        await update.message.reply_text("User belum pernah /start.")
        return
    context.user_data[ADMIN_TARGET_KEY] = target_tid
    _multi_clear(context)
    await db.set_onboarding_step(conn, actor, None)
    un = trow["username"] or "—"
    msg = await update.message.reply_text(
        f"Edit profil <code>{target_tid}</code> (@{un}). "
        f"Pilih field — tersimpan langsung, tanpa persetujuan:",
        reply_markup=_admin_profile_keyboard(),
    )
    if "admin_targets" not in context.user_data:
        context.user_data["admin_targets"] = {}
    context.user_data["admin_targets"][msg.message_id] = target_tid


def _daftar_clean_display(s: str) -> str:
    return (s or "—").replace("\n", " ").strip()[:120]


def _daftar_format_lines(
    entries: list[tuple[str, str | None, int]],
    *,
    show_telegram_id: bool = False,
) -> list[str]:
    lines = []
    for idx, (name, uname, tid) in enumerate(entries, 1):
        dn = html.escape(_daftar_clean_display(name))
        prefix = f"<code>{tid}</code> " if show_telegram_id else ""
        if uname:
            lines.append(f"{idx}. {prefix}{dn} — @{html.escape(uname)}")
        else:
            lines.append(f"{idx}. {prefix}{dn} — (tanpa username)")
    return lines


async def _reply_daftar_chunks(
    update: Update,
    title: str,
    lines: list[str],
    *,
    max_lines: int = 40,
    max_chars: int = 3400,
    pause_sec: float = 0.45,
) -> None:
    if not lines:
        await update.message.reply_text(f"{title}\n\nKosong.")
        return
    chunks: list[list[str]] = []
    buf: list[str] = []
    char_count = 0
    for line in lines:
        add_len = len(line) + 1
        if buf and (char_count + add_len > max_chars or len(buf) >= max_lines):
            chunks.append(buf)
            buf = []
            char_count = 0
        buf.append(line)
        char_count += add_len
    if buf:
        chunks.append(buf)
    total = len(chunks)
    for i, part in enumerate(chunks):
        head = title if total == 1 else f"{title} ({i + 1}/{total})"
        body = "\n".join(part)
        await update.message.reply_text(f"{head}\n\n{body}")
        if i < total - 1:
            await asyncio.sleep(pause_sec)


async def cmd_daftar(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    profile = profile_from_row(row) if row else {}
    dean_mode = can_daftar_as_dean(row["role"], profile) if row else False
    dean_fid = dean_faculty_id(profile) if dean_mode else ""
    lec_mode = can_daftar_as_lecturer(row["role"], profile) if row else False
    lec_cids = lecturer_class_ids(profile) if lec_mode else []

    if not row or not (can_report(row["role"], profile) or dean_mode or lec_mode):
        await update.message.reply_text(
            "Hanya admin, owner, dekan, atau dosen/coach (dengan lingkup yang sudah diisi)."
        )
        return
    if not context.args:
        # Build dynamic help lines showing available IDs with labels
        fac_opts = ", ".join(f"{x['id']} ({x['label']})" for x in CHOICES.get("faculties", []))
        maj_opts = ", ".join(f"{x['id']} ({x['label']})" for x in CHOICES.get("majors", []))
        cls_opts = ", ".join(f"{x['id']} ({x['label']})" for x in CHOICES.get("classes", []))
        ukm_opts = ", ".join(f"{x['id']} ({x['label']})" for x in CHOICES.get("clubs", []))
        await update.message.reply_text(
            "<b>Menu Daftar Pengguna:</b>\n"
            "<code>/daftar shishya</code> — Shishya & Yaksa\n"
            "<code>/daftar charya</code> — Staf, Admin, Owner\n"
            "<code>/daftar charyarthi</code> — Calon Staf / Pendaftar\n"
            "<code>/daftar pravesi</code> — MABA\n"
            "<code>/daftar purna</code> — Alumni / Purna Mahasiswa\n"
            "<code>/daftar publik</code> — Publik/Eksternal\n"
            "<code>/daftar kelompok &lt;nama_kelompok&gt;</code> (Bisa pakai nama kelompok, atau 'belum')\n"
            f"<code>/daftar fakultas &lt;id&gt;</code> — {html.escape(fac_opts)}\n"
            f"<code>/daftar jurusan &lt;id&gt;</code> — {html.escape(maj_opts)}\n"
            f"<code>/daftar kelas &lt;id&gt;</code> — {html.escape(cls_opts)}\n"
            f"<code>/daftar ukm &lt;id&gt;</code> — {html.escape(ukm_opts)}\n\n"
            "<b>Info Data Server (Admin/Owner):</b>\n"
            "<code>/daftar grup</code> — Lihat daftar grup yang diikuti bot\n"
            "<code>/daftar channel</code> — Lihat daftar channel yang diikuti bot\n\n"
            "Gunakan <code>/daftar id &lt;jenis&gt;</code> untuk memunculkan Telegram ID pengguna."
            + (
                "\n\n<i>Catatan: Dekan/Dosen hanya melihat hasil di lingkup masing-masing.</i>"
                if (dean_mode and dean_fid) or (lec_mode and lec_cids)
                else ""
            )
        )
        return
        
    if len(context.args) == 1:
        arg_lower = context.args[0].lower()
        if arg_lower == "id":
            return await cmd_list_id(update, context)
        elif arg_lower == "grup":
            return await cmd_list_grup(update, context)
        elif arg_lower == "channel":
            return await cmd_list_channel(update, context)

    show_telegram_id = False
    kind_idx = 0
    if len(context.args) >= 2 and context.args[0].lower() == "id":
        show_telegram_id = True
        kind_idx = 1
    kind = context.args[kind_idx].lower() if len(context.args) > kind_idx else ""
    # For sub-arguments like fakultas <id>, context.args will have them at kind_idx + 1
    parts_from_args = ["/daftar"] + context.args
    # Re-map parts logic:
    # Instead of rewriting all `len(parts) > kind_idx + 1` to `len(context.args) > kind_idx + 1`, 
    # we can just mock parts:
    parts = ["/daftar"] + context.args
    # Adjust kind_idx for parts array (since parts has the command at index 0)
    kind_idx += 1
    cur = await conn.execute(
        """
        SELECT telegram_id, username, first_name, last_name, role, profile_json
        FROM users
        ORDER BY created_at ASC, telegram_id ASC
        """
    )
    all_rows = await cur.fetchall()
    matching: list[tuple[str, str | None, int]] = []
    title = "Daftar"

    def push_row(r, p: dict) -> None:
        name = (
            p.get("full_name")
            or f"{r['first_name'] or ''} {r['last_name'] or ''}".strip()
            or "—"
        )
        matching.append((name, r["username"], int(r["telegram_id"])))

    if kind == "all":
        title = "Daftar semua user"
        for r in all_rows:
            p = json.loads(r["profile_json"] or "{}")
            push_row(r, p)
    elif kind == "shishya":
        title = "Daftar Shishya"
        for r in all_rows:
            if r["role"] in (ROLE_STUDENT, ROLE_BEM):
                p = json.loads(r["profile_json"] or "{}")
                push_row(r, p)
    elif kind == "charya":
        title = "Daftar Charya"
        for r in all_rows:
            if r["role"] in (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL):
                p = json.loads(r["profile_json"] or "{}")
                push_row(r, p)
    elif kind == "pravesi":
        title = "Daftar Pravesi"
        for r in all_rows:
            if r["role"] == ROLE_MABA:
                p = json.loads(r["profile_json"] or "{}")
                push_row(r, p)
    elif kind == "publik":
        title = "Daftar Publik"
        for r in all_rows:
            if r["role"] == ROLE_PUBLIC:
                p = json.loads(r["profile_json"] or "{}")
                push_row(r, p)
    elif kind == "purna":
        title = "Daftar Purna (Alumni)"
        for r in all_rows:
            if r["role"] == ROLE_PURNA:
                p = json.loads(r["profile_json"] or "{}")
                push_row(r, p)
    elif kind in ("charyarthi", "calon", "pelamar"):
        title = "Daftar Chāryārthī (Pendaftar Staf)"
        for r in all_rows:
            if r["role"] == ROLE_CHARYARTHI:
                p = json.loads(r["profile_json"] or "{}")
                push_row(r, p)
    elif kind == "dosen":
        title = "Daftar dosen"
        for r in all_rows:
            if r["role"] in (ROLE_INTERNAL, ROLE_ADMIN, ROLE_OWNER):
                p = json.loads(r["profile_json"] or "{}")
                if profile_has_capability(p, "major_classes") or profile_has_capability(p, "general_classes"):
                    push_row(r, p)
    elif kind == "kelompok" and len(parts) > kind_idx + 1:
        g_name_input = parts[kind_idx + 1].lower()
        if g_name_input == "belum":
            title = "Daftar — Belum Dapat Kelompok"
            for r in all_rows:
                if r["role"] == "maba":
                    p = json.loads(r["profile_json"] or "{}")
                    if not p.get("maba_group"):
                        push_row(r, p)
        else:
            target_mg = None
            for mg_id, mg_name in MABA_GROUP_NAMES.items():
                if mg_name.lower() == g_name_input:
                    target_mg = mg_id
                    break
            if not target_mg:
                await update.message.reply_text(f"Kelompok '{g_name_input}' tidak ditemukan. (Gunakan argumen 'belum' untuk maba yang belum diplot)")
                return
            title = f"Daftar — Kelompok {MABA_GROUP_NAMES[target_mg]}"
            for r in all_rows:
                if r["role"] == "maba":
                    p = json.loads(r["profile_json"] or "{}")
                    if str(p.get("maba_group", "")) == str(target_mg):
                        push_row(r, p)
    elif kind == "fakultas" and len(parts) > kind_idx + 1:
        fid = parts[kind_idx + 1].lower()
        title = f"Daftar — {choice_label('faculties', fid)}"
        for r in all_rows:
            p = json.loads(r["profile_json"] or "{}")
            if p.get("faculty") == fid or p.get("staff_faculty") == fid:
                push_row(r, p)
    elif kind == "jurusan" and len(parts) > kind_idx + 1:
        mid = parts[kind_idx + 1].lower()
        title = f"Daftar — Jurusan {choice_label('majors', mid)}"
        for r in all_rows:
            p = json.loads(r["profile_json"] or "{}")
            if p.get("major") == mid or p.get("staff_major") == mid:
                push_row(r, p)
    elif kind == "kelas" and len(parts) > kind_idx + 1:
        cid = canonical_choice_id("classes", parts[kind_idx + 1].lower())
        title = f"Daftar — Kelas {choice_label('classes', cid)}"
        for r in all_rows:
            p = json.loads(r["profile_json"] or "{}")
            enrolled = student_enrolled_class_ids(p, role=r.get("role", ""))
            teaching = lecturer_class_ids(p)
            if cid in enrolled or cid in teaching:
                push_row(r, p)
    elif kind == "ukm" and len(parts) > kind_idx + 1:
        uid = parts[kind_idx + 1].lower()
        title = f"Daftar — UKM {choice_label('clubs', uid)}"
        for r in all_rows:
            p = json.loads(r["profile_json"] or "{}")
            enrolled = normalize_multi_choice_value(p.get("club_enrolled"))
            if uid in enrolled:
                push_row(r, p)
    else:
        await update.message.reply_text(
            "Format tidak dikenali. Ketik /daftar untuk bantuan singkat."
        )
        return

    is_global_admin = row["role"] in (ROLE_OWNER, ROLE_ADMIN)
    was_filtered = False
    original_match_count = len(matching)
    
    apply_scope = not is_global_admin and ((dean_mode and dean_fid) or (lec_mode and lec_cids))
    if apply_scope:
        if kind in ("publik", "charyarthi", "calon", "pelamar"):
            apply_scope = False
        elif lec_mode and not (dean_mode and dean_fid) and kind in ("dosen", "charya", "purna"):
            apply_scope = False

    if apply_scope:
        was_filtered = True
        kept: list[tuple[str, str | None, int]] = []
        for name, un, tid in matching:
            r = next((x for x in all_rows if int(x["telegram_id"]) == tid), None)
            if not r:
                continue
            p = json.loads(r["profile_json"] or "{}")
            r_role = r.get("role", "")
            
            in_scope = False
            if dean_mode and dean_fid and user_in_dean_faculty_scope(p, dean_fid, role=r_role):
                in_scope = True
            if not in_scope and lec_mode and lec_cids and user_in_lecturer_scope(p, lec_cids, role=r_role):
                in_scope = True
                
            if in_scope:
                kept.append((name, un, tid))
        matching = kept

    # Jika kosong karena terpotong batasan wewenang/scope
    if not matching:
        if was_filtered and original_match_count > 0:
            scope_items = []
            if dean_mode and dean_fid:
                scope_items.append(f"Fakultas: {choice_label('faculties', dean_fid)}")
            if lec_mode and lec_cids:
                c_lbls = [choice_label('classes', c) for c in lec_cids]
                scope_items.append(f"Kelas Ajar: {', '.join(c_lbls)}")
            scope_str = " | ".join(scope_items) if scope_items else "Lingkup wewenang Anda"
            msg = (
                f"<b>{title}</b>\n\n"
                f"⚠️ <i>Tidak ada pengguna di dalam lingkup wewenang Anda.</i>\n\n"
                f"💡 <b>Catatan:</b> Data ini ada di sistem ({original_match_count} pengguna), "
                f"namun Anda dibatasi hanya untuk melihat pengguna di lingkup Anda ({scope_str})."
            )
            await update.message.reply_text(msg)
            return

    # Beri catatan header jika data difilter oleh batasan lingkup
    if was_filtered and original_match_count > len(matching):
        title = f"{title}\n<i>(Dibatasi lingkup Anda: {len(matching)} dari {original_match_count} total)</i>"

    # Removed alphabetical sort to preserve the SQL order (created_at ASC)
    out_lines = _daftar_format_lines(matching, show_telegram_id=show_telegram_id)
    await db.add_audit(
        conn,
        update.effective_user.id,
        "daftar",
        f"{kind} id={int(show_telegram_id)} count={len(matching)}",
    )
    await _reply_daftar_chunks(
        update,
        title,
        out_lines,
    )


async def cmd_list_id(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    profile = profile_from_row(row) if row else {}
    dean_mode = can_daftar_as_dean(row["role"], profile) if row else False
    lec_mode = can_daftar_as_lecturer(row["role"], profile) if row else False

    if not row or not (can_report(row["role"], profile) or dean_mode or lec_mode):
        await update.message.reply_text(
            "Hanya admin, owner, dekan, atau dosen/coach yang bisa melihat daftar ID."
        )
        return

    lines = []
    
    lines.append("🏢 <b>FAKULTAS</b>")
    lines.append("<blockquote>")
    for f in CHOICES.get("faculties", []):
        lines.append(f"<code>{f.get('id', '')}</code> : {f.get('label', '')}")
    lines.append("\n</blockquote>")
    
    lines.append("📚 <b>JURUSAN</b>")
    lines.append("<blockquote>")
    for m in CHOICES.get("majors", []):
        lines.append(f"<code>{m.get('id', '')}</code> : {m.get('label', '')}")
    lines.append("\n</blockquote>")
    
    lines.append("🏫 <b>KELAS</b>")
    lines.append("<blockquote>")
    for c in CHOICES.get("classes", []):
        lines.append(f"<code>{c.get('id', '')}</code> : {c.get('label', '')}")
    lines.append("\n</blockquote>")

    lines.append("🏆 <b>UKM</b>")
    lines.append("<blockquote>")
    for u in CHOICES.get("clubs", []):
        lines.append(f"<code>{u.get('id', '')}</code> : {u.get('label', '')}")
    lines.append("\n</blockquote>")
        
    lines.append("⠀")
        
    await _reply_daftar_chunks(
        update,
        "Daftar ID Unit",
        lines
    )


async def cmd_list_grup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or row["role"] not in (ROLE_OWNER, ROLE_ADMIN):
        await update.message.reply_text("Hanya admin atau owner yang bisa menggunakan fitur ini.")
        return

    chats = await db.list_active_bot_chats(conn, chat_type="group")
    if not chats:
        await update.message.reply_text("Bot belum terdeteksi aktif di grup mana pun.")
        return

    lines = ["<b>Daftar Grup yang Diikuti Bot:</b>", ""]
    for cid, title in chats:
        lines.append(f"<code>{cid}</code> — {title}")
    
    await update.message.reply_text("\n".join(lines))


async def cmd_list_channel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or row["role"] not in (ROLE_OWNER, ROLE_ADMIN):
        await update.message.reply_text("Hanya admin atau owner yang bisa menggunakan fitur ini.")
        return

    chats = await db.list_active_bot_chats(conn, chat_type="channel")
    if not chats:
        await update.message.reply_text("Bot belum terdeteksi aktif di channel mana pun.")
        return

    lines = ["<b>Daftar Channel yang Diikuti Bot:</b>", ""]
    for cid, title in chats:
        lines.append(f"<code>{cid}</code> — {title}")
    
    await update.message.reply_text("\n".join(lines))


async def cmd_setrole(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("Hanya owner yang bisa /setrole.")
        return
    msg = update.message
    parsed = parse_setrole_command(msg)
    if not parsed:
        await update.message.reply_text(
            "Pakai:\n"
            "<code>/setrole <admin|internal|student|purna|maba|public> @user1 @user2</code>\n"
            "atau balas pesan seseorang lalu <code>/setrole <role></code>\n\n"
            "💡 <b>Tutup Generasi Massal:</b>\n"
            "Gunakan <code>/setrole purna all</code> (atau <code>shishya</code>) untuk meluluskan seluruh mahasiswa secara massal.\n\n"
            "Owner tetap hanya satu (di .env); tidak bisa set owner ke orang lain.",
            parse_mode="HTML",
        )
        return
    role = parsed.role
    if role not in (
        ROLE_OWNER,
        ROLE_ADMIN,
        ROLE_INTERNAL,
        ROLE_BEM,
        ROLE_STUDENT,
        ROLE_PURNA,
        ROLE_MABA,
        ROLE_PUBLIC,
    ):
        await update.message.reply_text(
            "Role tidak dikenal. Gunakan admin, internal, bem, student, purna, maba, atau public."
        )
        return
    conn = _conn(context)
    db = _db(context)

    # Penanganan transisi role massal (Tutup Generasi)
    if parsed.is_mass:
        if role != ROLE_PURNA:
            await update.message.reply_text(
                "⚠️ Fitur massal (<code>all</code>, <code>shishya</code>, <code>massal</code>, <code>semua</code>) "
                "hanya diizinkan untuk mengubah peran ke <b>Purna</b> (Purvashishya) saat penutupan generasi demi keamanan sistem.\n\n"
                "Untuk role lain, silakan sebutkan @username atau balas pesan pengguna secara spesifik.",
                parse_mode="HTML",
            )
            return

        actor = update.effective_user.id
        total, counts, processed = await db.mass_set_role_purna(conn, actor, parsed.mass_target or "all")
        if total == 0:
            target_desc = "Shishya" if (parsed.mass_target or "").lower() in ("student", "shishya", "students", "shishyas") else ("BEM" if (parsed.mass_target or "").lower() == "bem" else "Shishya / BEM")
            await update.message.reply_text(
                f"ℹ️ Tidak ditemukan mahasiswa aktif ({target_desc}) yang perlu dialihkan ke Purna.",
                parse_mode="HTML",
            )
            return

        # Notifikasi ke mahasiswa yang diluluskan (throttled)
        notif_text = (
            "🎓 <b>Pemberitahuan Kelulusan Generasi</b>\n\n"
            "Selamat! Generasi akademik telah resmi ditutup, dan status Anda kini telah diperbarui menjadi "
            "<b>🎓 Purna Shishya (Alumni)</b>.\n\n"
            "• SKS Anda telah dibukukan secara permanen ke akumulasi akademik.\n"
            "• Anda dapat mencetak <b>Ijazah</b> melalui perintah <code>/ijazah</code>.\n"
            "• Anda dapat melihat <b>Transkrip Nilai</b> melalui perintah <code>/transkrip</code>.\n\n"
            "Terima kasih atas dedikasi dan perjalanan belajar Anda di Dhruva!"
        )
        for item in processed:
            tid = item["telegram_id"]
            try:
                await _revalidate_filtered_choice_fields(conn, db, tid)
            except Exception:
                pass
            try:
                await context.bot.send_message(chat_id=tid, text=notif_text, parse_mode="HTML")
                await asyncio.sleep(0.05)
            except Exception:
                pass

        lines_summary = [
            "🎓 <b>Penutupan Generasi — Transisi Massal ke Purna Shishya Selesai</b>\n",
            f"• Total mahasiswa yang diluluskan: <b>{total}</b> orang",
            f"• Rincian peran: Shishya (<code>{counts.get(ROLE_STUDENT, 0)}</code>), BEM (<code>{counts.get(ROLE_BEM, 0)}</code>)\n",
            "<b>Catatan Sistem:</b>",
            "✅ Seluruh SKS aktif telah dibukukan ke akumulasi (<code>accumulated_sks</code>).",
            "✅ NIM resmi (<code>student_id</code>) tetap dipertahankan untuk akses Ijazah & Transkrip.",
            "✅ Kelas dan UKM aktif telah dibersihkan siap untuk generasi baru.\n",
            "<b>Daftar Mahasiswa:</b>",
        ]
        for item in processed[:35]:
            uname_part = f" (@{item['username']})" if item.get("username") else ""
            nim_part = f" [NIM: {item['nim']}]" if item.get("nim") and item['nim'] != "-" else ""
            lines_summary.append(f"• {html.escape(item['full_name'])}{uname_part}{nim_part} → {role_display(ROLE_PURNA)}")

        if len(processed) > 35:
            lines_summary.append(f"<i>...dan {len(processed) - 35} mahasiswa lainnya.</i>")

        await update.message.reply_text("\n".join(lines_summary), parse_mode="HTML")
        return
    extra = await db.find_ids_by_usernames(conn, parsed.mention_usernames)
    targets: set[int] = set(parsed.target_ids) | set(extra)
    if not targets:
        await update.message.reply_text("Sebutkan user dengan @mention atau reply pesannya.")
        return
    if role == ROLE_OWNER:
        if len(targets) > 1:
            await update.message.reply_text(
                "Hanya satu akun yang bisa jadi owner (OWNER_ID di .env)."
            )
            return
        tid_one = next(iter(targets))
        if tid_one != OWNER_ID:
            await update.message.reply_text(
                "Tidak bisa menjadikan user lain sebagai owner. Gunakan admin/lecturer/student."
            )
            return
    lines_out: list[str] = []
    actor = update.effective_user.id
    for tid in sorted(targets):
        urow = await user_row(conn, db, tid)
        if not urow:
            uname = "(tanpa username)"
            try:
                chat = await context.bot.get_chat(tid)
                if chat.username:
                    uname = f"@{chat.username}"
            except Exception:
                pass
            lines_out.append(f"• {uname} belum /start — dilewati.")
            continue
        prof = profile_from_row(urow)
        full_name = (
            prof.get("full_name")
            or f"{urow['first_name'] or ''} {urow['last_name'] or ''}".strip()
            or (f"@{urow['username']}" if urow["username"] else str(tid))
        )
        escaped_name = html.escape(str(full_name))
        if role == ROLE_OWNER and tid != OWNER_ID:
            lines_out.append(f"• {escaped_name} — tidak bisa dijadikan owner.")
            continue
        await db.set_role(conn, tid, role)
        await db.add_audit(conn, actor, "set_role", f"{tid}->{role}")
        await _revalidate_filtered_choice_fields(conn, db, tid)
        lines_out.append(f"• {escaped_name} → {role_display(role)}")
        
        extra_text = ""
        if role == ROLE_MABA:
            mg = prof.get("maba_group")
            if not mg:
                cur_maba = await conn.execute("SELECT COUNT(*) as c FROM users WHERE role = 'maba'")
                maba_order_row = await cur_maba.fetchone()
                m_order = int(maba_order_row["c"]) if maba_order_row else 1
                mg = ((m_order - 1) % 4) + 1
                await db.set_profile_partial(conn, tid, {"maba_group": mg})
            
            link = "(Grup kelompok belum disetel oleh admin)"
            try:
                if len(MABA_GROUP_GIDS) >= mg:
                    gid = MABA_GROUP_GIDS[mg - 1]
                    invite = await context.bot.create_chat_invite_link(
                        chat_id=gid, 
                        member_limit=1, 
                        name=f"Maba {tid}"
                    )
                    link = invite.invite_link
            except Exception as e:
                log.warning("Gagal membuat invite link Maba %s: %s", tid, e)
                link = "(Gagal mendapatkan tautan grup. Pastikan bot adalah admin di grup kelompok.)"
                
            extra_text = f"\n\nKamu ditempatkan di Kelompok {MABA_GROUP_NAMES.get(mg, mg)}.\nSilakan bergabung ke grup kelompokmu:\n{link}"

            if KELOMPOK_GID:
                try:
                    name_str = html.escape(str(prof.get("full_name", "Tanpa Nama")))
                    uname_str = f"@{html.escape(str(urow['username']))}" if urow.get("username") else "-"
                    msg_kelompok = (
                        f"📣 <b>Alokasi Kelompok MABA (Jalur Admin)</b>\n\n"
                        f"<b>Nama:</b> <a href=\"tg://user?id={tid}\">{name_str}</a>\n"
                        f"<b>Username:</b> {uname_str}\n"
                        f"<b>Kelompok:</b> {MABA_GROUP_NAMES.get(mg, mg)}"
                    )
                    await context.bot.send_message(chat_id=KELOMPOK_GID, text=msg_kelompok, parse_mode="HTML")
                except Exception as e:
                    log.warning("Gagal mengirim info kelompok admin ke %s: %s", KELOMPOK_GID, e)
        try:
            await context.bot.send_message(
                chat_id=tid,
                text=f"Peran kamu diubah menjadi: <b>{role_display(role)}</b>{extra_text}",
            )
        except Exception:
            pass
    await update.message.reply_text(
        "Set role selesai:\n" + "\n".join(lines_out)[:4000]
    )


async def cmd_generasi_tutup(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Perintah owner /generasi_tutup [konfirmasi] — Meluluskan seluruh shishya aktif ke purna."""
    if not update.effective_user or not update.message:
        return
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("Hanya owner yang berhak menutup generasi.")
        return

    args = context.args or []
    sub = (args[0] if args else "").lower().strip()

    conn = _conn(context)
    db = _db(context)

    # Hitung kandidat aktif
    cur = await conn.execute(
        "SELECT COUNT(*) as c FROM users WHERE role IN (?, ?)",
        (ROLE_STUDENT, ROLE_BEM),
    )
    row = await cur.fetchone()
    active_count = int(row["c"]) if row else 0

    if sub not in ("konfirmasi", "confirm", "ya", "yes"):
        await update.message.reply_text(
            f"🎓 <b>Penutupan Generasi Akademik (Tutup Generasi)</b>\n\n"
            f"Saat ini terdapat <b>{active_count}</b> mahasiswa aktif (Shishya & BEM).\n\n"
            f"Jika generasi ditutup:\n"
            f"1. Seluruh Shishya & BEM akan diubah perannya menjadi <b>Purna Shishya (Alumni)</b>.\n"
            f"2. SKS semester berjalan akan dibukukan ke <code>accumulated_sks</code>.\n"
            f"3. NIM (<code>student_id</code>) tetap disimpan permanen untuk Transkrip (<code>/transkrip</code>) & Ijazah (<code>/ijazah</code>).\n"
            f"4. Kelas & UKM aktif dibersihkan agar bot siap digunakan untuk generasi berikutnya.\n\n"
            f"Ketik <code>/generasi_tutup konfirmasi</code> untuk mengeksekusi penutupan generasi.\n"
            f"Atau gunakan <code>/setrole purna all</code>.",
            parse_mode="HTML",
        )
        return

    # Eksekusi langsung
    actor = update.effective_user.id
    total, counts, processed = await db.mass_set_role_purna(conn, actor, "all")
    if total == 0:
        await update.message.reply_text(
            "ℹ️ Tidak ada mahasiswa aktif (Shishya/BEM) yang ditemukan untuk dialihkan ke Purna.",
            parse_mode="HTML",
        )
        return

    notif_text = (
        "🎓 <b>Pemberitahuan Kelulusan Generasi</b>\n\n"
        "Selamat! Generasi akademik telah resmi ditutup, dan status Anda kini telah diperbarui menjadi "
        "<b>🎓 Purna Shishya (Alumni)</b>.\n\n"
        "• SKS Anda telah dibukukan secara permanen ke akumulasi akademik.\n"
        "• Anda dapat mencetak <b>Ijazah</b> melalui perintah <code>/ijazah</code>.\n"
        "• Anda dapat melihat <b>Transkrip Nilai</b> melalui perintah <code>/transkrip</code>.\n\n"
        "Terima kasih atas dedikasi dan perjalanan belajar Anda di Dhruva!"
    )
    for item in processed:
        tid = item["telegram_id"]
        try:
            await _revalidate_filtered_choice_fields(conn, db, tid)
        except Exception:
            pass
        try:
            await context.bot.send_message(chat_id=tid, text=notif_text, parse_mode="HTML")
            await asyncio.sleep(0.05)
        except Exception:
            pass

    lines_summary = [
        "🎓 <b>Penutupan Generasi — Transisi Massal ke Purna Shishya Selesai</b>\n",
        f"• Total mahasiswa yang diluluskan: <b>{total}</b> orang",
        f"• Rincian peran: Shishya (<code>{counts.get(ROLE_STUDENT, 0)}</code>), BEM (<code>{counts.get(ROLE_BEM, 0)}</code>)\n",
        "<b>Catatan Sistem:</b>",
        "✅ Seluruh SKS aktif telah dibukukan ke akumulasi (<code>accumulated_sks</code>).",
        "✅ NIM resmi (<code>student_id</code>) tetap dipertahankan untuk akses Ijazah & Transkrip.",
        "✅ Kelas dan UKM aktif telah dibersihkan siap untuk generasi baru.\n",
        "<b>Daftar Mahasiswa:</b>",
    ]
    for item in processed[:35]:
        uname_part = f" (@{item['username']})" if item.get("username") else ""
        nim_part = f" [NIM: {item['nim']}]" if item.get("nim") and item['nim'] != "-" else ""
        lines_summary.append(f"• {html.escape(item['full_name'])}{uname_part}{nim_part} → {role_display(ROLE_PURNA)}")

    if len(processed) > 35:
        lines_summary.append(f"<i>...dan {len(processed) - 35} mahasiswa lainnya.</i>")

    await update.message.reply_text("\n".join(lines_summary), parse_mode="HTML")


cmd_tutup_generasi = cmd_generasi_tutup


async def cmd_generasi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Perintah owner /generasi — Melihat status generasi aktif & panduan sub menu generasi."""
    if not update.effective_user or not update.message:
        return
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("Hanya owner yang berhak melihat atau mengatur generasi.")
        return

    conn = _conn(context)
    db = _db(context)

    cur_gen = await db.get_setting(conn, "current_generasi", "1")
    await update.message.reply_text(
        f"🏛️ <b>Manajemen Generasi Akademik</b>\n\n"
        f"Status saat ini: <b>Generasi {cur_gen}</b>\n\n"
        f"<b>Sub Menu / Perintah Terkait:</b>\n"
        f"• <code>/generasi_atur &lt;nomor&gt;</code> — Mengatur nomor generasi aktif sistem (contoh: <code>/generasi_atur 1</code>).\n"
        f"• <code>/generasi_tutup [konfirmasi]</code> — Menutup generasi akademik & meluluskan seluruh mahasiswa aktif ke Purna Shishya (Alumni).",
        parse_mode="HTML",
    )


async def cmd_generasi_atur(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Perintah owner /generasi_atur <nomor> — Mengatur nomor generasi aktif di sistem."""
    if not update.effective_user or not update.message:
        return
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("Hanya owner yang berhak mengatur generasi.")
        return

    conn = _conn(context)
    db = _db(context)

    args = context.args or []
    if not args:
        cur_gen = await db.get_setting(conn, "current_generasi", "1")
        await update.message.reply_text(
            f"ℹ️ <b>Pengaturan Nomor Generasi</b>\n\n"
            f"Status saat ini: Generasi <b>{cur_gen}</b>\n\n"
            f"Gunakan: <code>/generasi_atur &lt;nomor&gt;</code>\n"
            f"<i>Contoh:</i> <code>/generasi_atur 1</code>",
            parse_mode="HTML",
        )
        return

    val_str = args[0].strip()
    if not val_str.isdigit() or int(val_str) < 1:
        await update.message.reply_text("❌ Nomor generasi harus berupa angka positif (contoh: <code>/generasi_atur 1</code>).", parse_mode="HTML")
        return

    new_gen = int(val_str)
    old_gen = await db.get_setting(conn, "current_generasi", "1")
    await db.set_setting(conn, "current_generasi", str(new_gen))
    await update.message.reply_text(
        f"✅ <b>Nomor Generasi Berhasil Diperbarui!</b>\n\n"
        f"• Generasi Sebelumnya: <b>{old_gen}</b>\n"
        f"• Generasi Aktif Sekarang: <b>{new_gen}</b>",
        parse_mode="HTML",
    )


cmd_setgenerasi = cmd_generasi_atur


async def cmd_owner_reset(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or not is_owner(update.effective_user.id):
        await update.message.reply_text("Hanya owner yang berhak memicu menu reset ini.")
        return

    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("✅ Semua (tanpa users)", callback_data="orreset:act:ALL"[:64])],
            [
                InlineKeyboardButton("🧾 Presensi: semua", callback_data="orreset:act:ATT_ALL"[:64]),
                InlineKeyboardButton("📚 Presensi: per matkul", callback_data="orreset:act:ATT_CLASS"[:64]),
            ],
            [InlineKeyboardButton("🆔 Presensi: per id", callback_data="orreset:act:ATT_SESSION"[:64])],
            [
                InlineKeyboardButton("💳 Agra: semua", callback_data="orreset:act:AGRA_ALL"[:64]),
                InlineKeyboardButton("👤 Agra: per user", callback_data="orreset:act:AGRA_USER"[:64]),
            ],
            [
                InlineKeyboardButton("🧩 Audit log: semua", callback_data="orreset:act:AUD_ALL"[:64]),
                InlineKeyboardButton("♻️ Reset semua data per user", callback_data="orreset:act:USER_ALL"[:64]),
            ],
            [
                InlineKeyboardButton(
                    "🧼 Reset semua user (kecuali env)",
                    callback_data="orreset:act:USER_ALL_EXCEPT_ENV"[:64],
                ),
                InlineKeyboardButton("🧾 Requests: semua", callback_data="orreset:act:REQ_ALL"[:64]),
            ],
            [
                InlineKeyboardButton("📝 Tugas: semua", callback_data="orreset:act:TASK_ALL"[:64]),
            ],
            [
                InlineKeyboardButton(
                    "🎓 RESET PERIODE AKADEMIK",
                    callback_data="orreset:act:ACADEMIC_PERIOD"[:64],
                )
            ],
            [InlineKeyboardButton("❌ Cancel", callback_data="orreset:cancel"[:64])],
        ]
    )

    await update.message.reply_text(
        "Menu reset data (owner). Pilih varian, lalu konfirmasi untuk menghapus data.",
        reply_markup=kb,
    )


async def cmd_pending(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or not can_approve_profile(row["role"], profile_from_row(row)):
        await update.message.reply_text("Hanya admin/owner.")
        return
    pending = await db.list_pending_profile_requests(conn)
    if not pending:
        await update.message.reply_text("Tidak ada pengajuan tertunda.")
        return
    for p in pending[:10]:
        prop = json.loads(p["proposed_json"])
        preview = json.dumps(prop, ensure_ascii=False)[:180]
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅", callback_data=f"a:{p['id']}:1"[:32]
                    ),
                    InlineKeyboardButton(
                        "❌", callback_data=f"a:{p['id']}:0"[:32]
                    ),
                ]
            ]
        )
        await update.message.reply_text(
            f"#{p['id']} dari <code>{p['telegram_id']}</code>\n<code>{preview}</code>",
            reply_markup=kb,
        )


async def cmd_fix_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    u = update.effective_user
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, u.id)
    if not row or not is_owner(u.id):
        await update.message.reply_text("Perintah ini hanya untuk Owner.")
        return

    msg = await update.message.reply_text("⏳ Sedang memvalidasi dan merekapitulasi ulang seluruh profil user...\nMohon tunggu, ini bisa memakan waktu beberapa saat.")
    try:
        cur = await conn.execute("SELECT telegram_id, role, profile_json FROM users")
        rows = await cur.fetchall()
        count = 0
        for r in rows:
            uid = r["telegram_id"]
            prof = json.loads(r["profile_json"] or "{}")
            await db.set_profile_partial(conn, uid, prof)
            count += 1
        await conn.commit()
        await msg.edit_text(f"✅ Berhasil memvalidasi ulang dan memperbarui data untuk {count} profil.")
    except Exception as e:
        await msg.edit_text(f"❌ Error saat memproses: {e}")


async def cmd_log(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or not can_view_sensitive_logs(row["role"], profile_from_row(row)):
        await update.message.reply_text("Anda tidak berhak melihat log audit.")
        return
    if not context.args or context.args[0].lower() == "help":
        await update.message.reply_text(
            "<b>Menu Log Sistem:</b>\n"
            "<code>/log terbaru</code> — Ringkasan 15 log terbaru\n"
            "<code>/log agra [all|@user]</code> — Riwayat Agra\n"
            "<code>/log fakultas &lt;id&gt;</code> — Filter fakultas\n"
            "<code>/log jurusan &lt;id_jurusan&gt;</code> — Filter jurusan\n"
            "<code>/log kelas &lt;id_kelas&gt;</code> — Filter kelas\n"
            "<code>/log ukm &lt;id_ukm&gt;</code> — Filter UKM\n"
            "<code>/log nama &lt;potongan nama&gt;</code> — Filter nama\n"
        )
        return

    faculty_id = major_id = class_id = ukm_id = name_sub = None
    if len(context.args) >= 2 and context.args[0].lower() == "fakultas":
        faculty_id = context.args[1]
    elif len(context.args) >= 2 and context.args[0].lower() == "jurusan":
        major_id = context.args[1]
    elif len(context.args) >= 2 and context.args[0].lower() == "kelas":
        class_id = context.args[1]
    elif len(context.args) >= 2 and context.args[0].lower() == "ukm":
        ukm_id = context.args[1]
    elif len(context.args) >= 2 and context.args[0].lower() == "nama":
        name_sub = " ".join(context.args[1:])
    elif len(context.args) >= 1 and context.args[0].lower() == "agra":
        context.args = context.args[1:]
        return await cmd_agralog(update, context, from_log_cmd=True)
    elif len(context.args) == 1 and context.args[0].lower() == "terbaru":
        pass
    else:
        await update.message.reply_text("Filter log tidak valid. Ketik /log untuk panduan.")
        return

    filtered = faculty_id is not None or major_id is not None or class_id is not None or ukm_id is not None or name_sub is not None
    if filtered:
        ids = await db.user_ids_matching_profile_filter(
            conn,
            faculty_id=faculty_id,
            major_id=major_id,
            class_id=class_id,
            ukm_id=ukm_id,
            name_substring=name_sub,
        )
        if not ids:
            await update.message.reply_text("Tidak ada user yang cocok dengan filter.")
            return
        audit_rows = await db.audit_log_for_actors(conn, ids, limit=20)
        agra_rows = await db.agra_ledger_for_targets(conn, ids, limit=15)
        hdr = []
        if faculty_id:
            hdr.append(f"fakultas <code>{faculty_id}</code>")
        if major_id:
            hdr.append(f"jurusan <code>{major_id}</code>")
        if class_id:
            hdr.append(f"kelas <code>{class_id}</code>")
        if ukm_id:
            hdr.append(f"ukm <code>{ukm_id}</code>")
        if name_sub:
            hdr.append(f"nama <code>{name_sub}</code>")
        lines = [f"<b>Log</b> (filter: {', '.join(hdr)})", ""]
    else:
        cur = await conn.execute(
            "SELECT * FROM audit_log ORDER BY id DESC LIMIT 15",
        )
        audit_rows = await cur.fetchall()
        agra_rows = await db.agra_report(conn, limit=8)
        lines = ["<b>Log audit (15 terakhir)</b>", ""]

    lines.append("<b>Audit</b>")
    if not audit_rows:
        lines.append("<i>Kosong.</i>")
    else:
        for r in audit_rows:
            ts = format_local_time(r["created_at"])
            det = html.escape(str(r["detail"] or "")[:120])
            act = html.escape(str(r["action"] or ""))
            lines.append(f"• <code>{ts}</code> <code>{act}</code> — {det}")
    lines.extend(["", "<b>Agra (deskripsi — mod only)</b>"])
    if not agra_rows:
        lines.append("<i>Kosong.</i>")
    else:
        for g in agra_rows:
            ts = format_local_time(g["created_at"])
            desc_g = html.escape(str(g["description"] or "")[:80])
            lines.append(
                f"• <code>{ts}</code> →<code>{g['target_telegram_id']}</code> <b>{g['amount']}</b> — <i>{desc_g}</i>"
            )
    buf = []
    char_count = 0
    for l in lines:
        if char_count + len(l) + 1 > 3800:
            buf.append("<i>...(terpotong karena terlalu panjang)</i>")
            break
        buf.append(l)
        char_count += len(l) + 1
    await update.message.reply_text("\n".join(buf), parse_mode="HTML")


async def cmd_all_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    await update.message.reply_text(
        "<b>Menu Mention Grup (/tagall)</b>\n"
        "<code>/all [pesan]</code> — Mention semua anggota grup\n"
        "<code>/all &lt;role&gt; [pesan]</code> — Filter role (contoh: shishya, pravesi, charya, publik)\n"
        "<code>/all fakultas &lt;id&gt; [pesan]</code> — Filter fakultas\n"
        "<code>/all jurusan &lt;id&gt; [pesan]</code> — Filter jurusan\n"
        "<code>/all kelas &lt;id&gt; [pesan]</code> — Filter kelas\n"
        "<code>/all ukm &lt;id&gt; [pesan]</code> — Filter UKM\n\n"
        "Pesan bersifat opsional. Data yang dikirim akan otomatis dipecah agar tidak terkena limit."
    )

async def cmd_tagall(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
        
    conn = _conn(context)
    db = _db(context)
    actor = update.effective_user.id
    row = await user_row(conn, db, actor)
    if not row or not can_tag_all(row["role"], profile_from_row(row)):
        await update.message.reply_text("Hanya Staf, Pengajar, atau BEM yang bisa mengakses menu ini.")
        return
        
    return await cmd_all_help(update, context)

async def cmd_all(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message or not update.effective_chat:
        return
    if update.effective_chat.type not in ("group", "supergroup"):
        await update.message.reply_text("/all hanya bisa dipakai di grup.")
        return

    conn = _conn(context)
    db = _db(context)
    actor = update.effective_user.id
    row = await user_row(conn, db, actor)
    if not row or not can_tag_all(row["role"], profile_from_row(row)):
        await update.message.reply_text("Hanya Staf, Pengajar, atau BEM yang bisa melakukan tag all.")
        return

    # Request userbot to fetch members
    chat_id_str = str(update.effective_chat.id)
    success = False
    userbot_ids = []
    wait_msg = None
    try:
        req_id = await db.create_userbot_request(conn, chat_id_str, "GET_MEMBERS")
        
        # Send waiting message
        wait_msg = await update.message.reply_text("⏳ Mohon menunggu...")
        
        # Poll for result up to 10 seconds
        for _ in range(10):
            await asyncio.sleep(1)
            req_row = await db.get_userbot_request(conn, req_id)
            if req_row and req_row["status"] == "DONE":
                try:
                    userbot_ids = json.loads(req_row["result"])
                    success = True
                except Exception:
                    pass
                break
            elif req_row and req_row["status"] == "ERROR":
                break
    except Exception as e:
        log.error(f"Userbot request failed: {e}")
        pass
            
    # Fallback to group_seen_users if userbot fails
    if success and userbot_ids:
        all_ids = userbot_ids
    else:
        all_ids = await db.list_group_seen_user_ids(conn, update.effective_chat.id)
        
    try:
        if wait_msg:
            await wait_msg.delete()
    except Exception:
        pass
    ids = [tid for tid in all_ids if tid != actor]
    if not ids:
        await update.message.reply_text(
            "Belum ada user yang terdeteksi bot di grup ini."
        )
        return

    raw_text = (update.message.text or update.message.caption or "").strip()
    parts = raw_text.split(maxsplit=3)
    
    filter_type = None
    filter_val = None
    custom_body = ""
    
    if len(parts) > 1:
        possible_type = parts[1].lower()
        if possible_type in ("role", "fakultas", "jurusan", "ukm", "kelas", "kelompok"):
            if len(parts) > 2:
                filter_type = possible_type
                filter_val = parts[2].lower()
                if len(parts) > 3:
                    custom_body = parts[3]
            else:
                await update.message.reply_text(f"Nilai {possible_type} belum ditentukan.")
                return
        elif possible_type in ("umum", "publik", "pravesi", "shishya", "charya", "charyarthi"):
            filter_type = possible_type
            if len(parts) > 2:
                custom_body = raw_text.split(maxsplit=2)[2]
        else:
            # Not a filter keyword, so it's a message for all
            custom_body = raw_text.split(maxsplit=1)[1]
    
    filtered_ids = []
    if filter_type:
        for tid in ids:
            u_row = await user_row(conn, db, tid)
            if not u_row:
                continue
            u_role = u_row["role"]
            u_prof = profile_from_row(u_row)
            
            match = False
            if filter_type == "role" and u_role == filter_val:
                match = True
            elif filter_type == "publik" and u_role == "public":
                match = True
            elif filter_type == "pravesi" and u_role == "maba":
                match = True
            elif filter_type == "shishya" and u_role in ("student", "bem"):
                match = True
            elif filter_type == "charya" and u_role in ("internal", "admin", "owner"):
                match = True
            elif filter_type == "charyarthi" and u_role == ROLE_CHARYARTHI:
                match = True
            elif filter_type == "fakultas" and (str(u_prof.get("faculty", "")).lower() == filter_val or str(u_prof.get("staff_faculty", "")).lower() == filter_val):
                match = True
            elif filter_type == "jurusan" and (str(u_prof.get("major", "")).lower() == filter_val or str(u_prof.get("staff_major", "")).lower() == filter_val):
                match = True
            elif filter_type == "kelompok" and str(u_prof.get("maba_group", "")).lower() == filter_val:
                match = True
            elif filter_type == "umum":
                enrolled = student_enrolled_class_ids(u_prof, role=u_role)
                teaching = lecturer_class_ids(u_prof)
                if any(str(x).lower().startswith("umum_") for x in enrolled + teaching):
                    match = True
            elif filter_type == "ukm":
                enrolled = normalize_multi_choice_value(u_prof.get("club_enrolled", []))
                if filter_val in [str(x).lower() for x in enrolled]:
                    match = True
            elif filter_type == "kelas":
                enrolled = student_enrolled_class_ids(u_prof, role=u_role)
                teaching = lecturer_class_ids(u_prof)
                if filter_val in [str(x).lower() for x in enrolled + teaching]:
                    match = True
            
            if match:
                filtered_ids.append(tid)
        ids = filtered_ids

    if not ids:
        await update.message.reply_text("Tidak ada user yang cocok dengan filter tagall tersebut.")
        return

    await _execute_mention_batch(update, context, ids, custom_body)

async def _execute_mention_batch(update: Update, context: ContextTypes.DEFAULT_TYPE, ids: list[int], custom_body: str) -> None:
    custom_body_html = html.escape(custom_body)

    batch_size = 7
    pause_sec = 0.8
    chunks = [ids[i : i + batch_size] for i in range(0, len(ids), batch_size)]
    total = len(chunks)

    # Emoji love berbagai warna
    hearts = ["❤", "🧡", "💛", "💚", "💙", "💜", "🤎", "🖤", "🤍", "💖", "💗", "💘", "💝", "💕"]

    for idx, chunk in enumerate(chunks, start=1):
        mentions = " ".join(
            f'<a href="tg://user?id={tid}">{random.choice(hearts)}</a>' for tid in chunk
        )
        header = (
            f"Tag semua ({idx}/{total})" if total > 1 else "Tag semua"
        )
        text = (
            f"{custom_body_html}\n\n{mentions}"
            if custom_body_html
            else f"{header}\n\n{mentions}"
        )
        reply_to_id = update.message.reply_to_message.message_id if update.message.reply_to_message else None
        await update.message.reply_text(
            text,
            disable_web_page_preview=True,
            reply_to_message_id=reply_to_id
        )
        if idx < total:
            await asyncio.sleep(pause_sec)

    if custom_body_html:
        await update.message.reply_text("Summon ended.")

    conn = _conn(context)
    db = _db(context)
    actor = update.effective_user.id
    await db.add_audit(
        conn,
        actor,
        "tagall",
        f"chat={update.effective_chat.id} count={len(ids)} batches={total} msg={int(bool(custom_body))}",
    )


async def cmd_agratop(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    
    where_clause = ""
    title_suffix = ""
    is_all = False
    
    if context.args:
        args_lower = [a.lower() for a in context.args]
        if "all" in args_lower:
            is_all = True
            args_lower.remove("all")
            
        if args_lower:
            sub = args_lower[0]
            if sub == "shishya":
                where_clause = "WHERE u.role IN ('student', 'bem')"
                title_suffix = " (Shishya)"
            elif sub == "charya":
                where_clause = "WHERE u.role IN ('internal', 'admin', 'owner')"
                title_suffix = " (Charya)"
            elif sub == "publik":
                where_clause = "WHERE u.role = 'public'"
                title_suffix = " (Publik)"
            elif sub == "pravesi":
                where_clause = "WHERE u.role = 'maba'"
                title_suffix = " (Pravesi)"
            elif sub == "purna":
                where_clause = "WHERE u.role = 'purna'"
                title_suffix = " (Purna)"
                
    limit_clause = "" if is_all else "LIMIT 7"
    
    cur = await conn.execute(
        f"""
        SELECT t.target_telegram_id, t.total, u.profile_json, u.first_name, u.username
        FROM (
            SELECT target_telegram_id, SUM(amount) AS total
            FROM agra_ledger
            GROUP BY target_telegram_id
        ) t
        JOIN users u ON u.telegram_id = t.target_telegram_id
        {where_clause}
        ORDER BY t.total DESC
        {limit_clause}
        """
    )
    rows = await cur.fetchall()
    title = f"Daftar Semua Agra{title_suffix}" if is_all else f"7 Agra Tertinggi{title_suffix}"
    
    lines = []
    if not rows:
        lines.append("Belum ada data.")
    else:
        for idx, r in enumerate(rows, start=1):
            pj = json.loads(r["profile_json"] or "{}")
            name = (
                pj.get("full_name")
                or r["first_name"]
                or (f"@{r['username']}" if r["username"] else None)
                or "—"
            )
            total_s = f"{r['total']:,}"
            lines.append(f"{idx}. {total_s} - {html.escape(str(name))}")
            
    await _reply_daftar_chunks(update, title, lines)


async def cmd_agra_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    role = row["role"] if row else ROLE_STUDENT
    prof = profile_from_row(row) if row else {}
    
    if not context.args:
        lines = [
            "<b>Menu Agra</b>",
            "<code>/agra top</code> — Lihat peringkat Agra (7 besar)",
            "<code>/agra top shishya</code> — Top 7 (Student & BEM)",
            "<code>/agra top charya</code> — Top 7 (Staf/Petinggi)",
            "<code>/agra top pravesi</code> — Top 7 (MABA)",
            "<code>/agra top publik</code> — Top 7 (Eksternal)",
            "<i>(tambahkan kata 'all' untuk melihat semua. Contoh: /agra top charya all)</i>",
            "<code>/agra log</code> — Lihat riwayat Agra pribadi"
        ]
        
        if can_manage_agra(role, prof):
            lines.extend([
                "",
                "<b>Admin Agra</b>",
                "<code>/add [nominal] @user | [deskripsi]</code>",
                "<code>/transfer [nominal] @user | [deskripsi]</code>"
            ])
        await update.message.reply_text("\n".join(lines))
        return
        
    subcmd = context.args[0].lower()
    original_args = context.args[:]
    context.args = context.args[1:]
    try:
        if subcmd == "top": await cmd_agratop(update, context)
        elif subcmd == "log": await cmd_agralog(update, context)
        else: await update.message.reply_text("Sub-command Agra tidak ditemukan. Gunakan /agra untuk melihat menu.")
    finally:
        context.args = original_args

async def cmd_pindah_data(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not is_owner(update.effective_user.id) and (not row or row["role"] != ROLE_OWNER):
        await update.message.reply_text("Hanya owner yang bisa memindahkan data.")
        return
        
    if not context.args or len(context.args) < 2:
        await update.message.reply_text(
            "Format: <code>/pindah_data &lt;id_lama|@username_lama&gt; &lt;id_baru|@username_baru&gt;</code>\n\n"
            "<i>Catatan: Jangan sertakan tanda kurung siku &lt; &gt; saat mengetik perintah.</i>"
        )
        return
        
    old_raw = context.args[0].strip().strip("<>")
    new_raw = context.args[1].strip().strip("<>")
    
    # 1. Resolve user lama
    old_id, old_display = await resolve_target_user(conn, db, old_raw)
    if not old_id:
        await update.message.reply_text(f"User lama <code>{html.escape(old_raw)}</code> tidak ditemukan di database.")
        return
        
    old_user = await db.get_user(conn, old_id)
    if not old_user:
        await update.message.reply_text(f"User lama <code>{html.escape(old_raw)}</code> belum terdaftar di database.")
        return
        
    # 2. Resolve user baru
    new_id, new_display = await resolve_target_user(conn, db, new_raw)
    if not new_id:
        if new_raw.isdigit():
            new_id = int(new_raw)
        else:
            await update.message.reply_text(
                f"User baru <code>{html.escape(new_raw)}</code> tidak ditemukan.\n"
                "Jika akun baru belum pernah <code>/start</code> bot, silakan gunakan ID angka Telegram akun baru tersebut."
            )
            return
            
    old_id = int(old_user["telegram_id"])
    if old_id == new_id:
        await update.message.reply_text("ID lama dan baru sama!")
        return
        
    success = await db.migrate_user_data(conn, old_id, new_id)
    if success:
        await update.message.reply_text(
            f"✅ Berhasil memindahkan data dari <code>{html.escape(str(old_id))}</code> ke <code>{html.escape(str(new_id))}</code>."
        )
    else:
        await update.message.reply_text("❌ Gagal memindahkan data.")

async def cmd_cek_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or row["role"] not in (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL):
        await update.message.reply_text("Hanya staf/admin yang bisa cek user.")
        return
        
    if not context.args:
        await update.message.reply_text("Format: <code>/cek_user &lt;ID|@username&gt;</code>", parse_mode="HTML")
        return
        
    query = context.args[0]
    u = await db.get_user_by_username_or_id(conn, query)
    if not u:
        await update.message.reply_text(f"User {html.escape(str(query))} tidak ditemukan.", parse_mode="HTML")
        return
        
    pj = json.loads(u["profile_json"] or "{}")
    name = pj.get("full_name") or u["first_name"] or "—"
    un_str = f"@{html.escape(u['username'])}" if u['username'] else "—"
    
    lines = [
        f"<b>Data User:</b>",
        f"ID: <code>{u['telegram_id']}</code>",
        f"Username: {un_str}",
        f"Nama: {html.escape(str(name))}",
        f"Role: {html.escape(str(u['role']))}"
    ]
    await update.message.reply_text("\n".join(lines), parse_mode="HTML")

async def cmd_orreset_user(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or not is_owner(update.effective_user.id):
        await update.message.reply_text("Hanya owner yang bisa melakukan reset user.")
        return
        
    if not context.args:
        await update.message.reply_text("Format: <code>/orreset_user &lt;ID|@username&gt;</code>", parse_mode="HTML")
        return
        
    query = context.args[0]
    u = await db.get_user_by_username_or_id(conn, query)
    if not u:
        await update.message.reply_text(f"User {html.escape(str(query))} tidak ditemukan.")
        return
        
    uid = int(u["telegram_id"])
    result = await db.reset_user_all_data(conn, uid)
    if isinstance(result, dict):
        lines = [f"• {k}: <code>{v}</code>" for k, v in result.items()]
        await update.message.reply_text("<b>Reset semua data user selesai.</b>\n" + "\n".join(lines), parse_mode="HTML")
    else:
        await update.message.reply_text(f"<b>Reset selesai.</b>\n• count: <code>{result}</code>", parse_mode="HTML")

async def cmd_orreset_agra(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or not is_owner(update.effective_user.id):
        await update.message.reply_text("Hanya owner yang bisa melakukan reset agra.")
        return
        
    if not context.args:
        await update.message.reply_text("Format: <code>/orreset_agra &lt;ID|@username&gt;</code>", parse_mode="HTML")
        return
        
    query = context.args[0]
    u = await db.get_user_by_username_or_id(conn, query)
    if not u:
        await update.message.reply_text(f"User {html.escape(str(query))} tidak ditemukan.")
        return
        
    uid = int(u["telegram_id"])
    result = await db.reset_agra_for_user(conn, uid)
    if isinstance(result, dict):
        lines = [f"• {k}: <code>{v}</code>" for k, v in result.items()]
        await update.message.reply_text("<b>Reset agra user selesai.</b>\n" + "\n".join(lines), parse_mode="HTML")
    else:
        await update.message.reply_text(f"<b>Reset selesai.</b>\n• count: <code>{result}</code>", parse_mode="HTML")

async def cmd_addtag(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    if update.effective_chat.type not in ("group", "supergroup"):
        await update.message.reply_text("/addtag hanya bisa dipakai di grup.")
        return

    conn = _conn(context)
    db = _db(context)
    actor = update.effective_user.id
    row = await user_row(conn, db, actor)
    if not row or not can_tag_all(row["role"], profile_from_row(row)):
        await update.message.reply_text("Hanya Staf, Pengajar, atau BEM yang bisa melakukan add tag.")
        return

    if not context.args:
        await update.message.reply_text("Format: <code>/addtag 123456, 789012, ...</code>")
        return

    raw_args = " ".join(context.args)
    parts = [p.strip() for p in raw_args.replace(",", " ").split() if p.strip().isdigit()]
    
    if not parts:
        await update.message.reply_text("Tidak ada Telegram ID valid yang ditemukan.")
        return

    added = 0
    chat_id = update.effective_chat.id
    for tid_str in parts:
        tid = int(tid_str)
        u_row = await user_row(conn, db, tid)
        if u_row:
            username = u_row["username"]
            first_name = u_row["first_name"]
            last_name = u_row["last_name"]
            is_bot = u_row["is_bot"]
        else:
            username = None
            first_name = f"Manual Added {tid}"
            last_name = None
            is_bot = 0

        await db.touch_group_seen_user(
            conn,
            chat_id=chat_id,
            telegram_id=tid,
            username=username,
            first_name=first_name,
            last_name=last_name,
            is_bot=bool(is_bot)
        )
        added += 1

    await update.message.reply_text(f"Berhasil menambahkan {added} ID ke daftar tagall grup ini.")

async def cmd_users(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or row["role"] not in ("owner", "admin"):
        await update.message.reply_text("Hanya Owner atau Admin yang dapat mengelola data pengguna.")
        return

    if not context.args:
        lines = [
            "<b>Menu Manajemen Pengguna</b>",
            "<code>/users stats</code> — Menampilkan statistik total pengguna per role",
            "<code>/users find &lt;nama&gt;</code> — Mencari Telegram ID berdasarkan nama pengguna",
            "<code>/users staff</code> — Menampilkan daftar semua staf internal",
            "<code>/users admin</code> — Menampilkan daftar semua Admin dan Owner"
        ]
        await update.message.reply_text("\n".join(lines))
        return

    subcmd = context.args[0].lower()

    if subcmd == "stats":
        cur = await conn.execute("SELECT role, COUNT(*) as c FROM users GROUP BY role")
        rows = await cur.fetchall()
        
        total = 0
        role_counts = {}
        for r in rows:
            role = r["role"]
            c = r["c"]
            role_counts[role] = c
            total += c

        lines = [
            "<b>Statistik Pengguna</b>",
            f"Total Pengguna: <b>{total}</b>\n",
            "<b>Rincian per Role:</b>"
        ]
        
        for role, count in sorted(role_counts.items(), key=lambda x: x[1], reverse=True):
            lines.append(f"• {role.title()}: {count}")

        await update.message.reply_text("\n".join(lines))

    elif subcmd == "find":
        if len(context.args) < 2:
            await update.message.reply_text("Format: <code>/users find &lt;nama&gt;</code>")
            return
            
        query = " ".join(context.args[1:]).lower()
        matched = await db.user_ids_matching_profile_filter(conn, name_substring=query)
        
        # also search by first_name directly
        cur = await conn.execute("SELECT telegram_id FROM users WHERE lower(first_name) LIKE ?", (f"%{query}%",))
        first_name_matches = await cur.fetchall()
        for m in first_name_matches:
            if m["telegram_id"] not in matched:
                matched.append(m["telegram_id"])
        
        if not matched:
            await update.message.reply_text(f"Tidak ditemukan pengguna dengan nama mengandung '{query}'.")
            return
            
        lines = [f"<b>Hasil Pencarian '{query}' ({len(matched)} user):</b>"]
        for tid in matched[:50]: # limit to 50
            u_row = await user_row(conn, db, tid)
            if u_row:
                pj = profile_from_row(u_row)
                full_name = pj.get("full_name") or u_row["first_name"] or "Unknown"
                role = u_row["role"]
                lines.append(f"• <code>{tid}</code> - {full_name} ({role})")
                
        if len(matched) > 50:
            lines.append(f"<i>...dan {len(matched)-50} lainnya.</i>")
            
        await update.message.reply_text("\n".join(lines))

    elif subcmd == "staff":
        staff_ids = await db.get_all_staff_ids(conn)
        if not staff_ids:
            await update.message.reply_text("Belum ada staf internal terdaftar.")
            return
            
        lines = [f"<b>Daftar Staf Internal ({len(staff_ids)}):</b>"]
        for tid in staff_ids:
            u_row = await user_row(conn, db, tid)
            if u_row:
                username = f"@{u_row['username']}" if u_row["username"] else u_row["first_name"]
                lines.append(f"• <code>{tid}</code> - {username}")
        await update.message.reply_text("\n".join(lines))

    elif subcmd == "admin":
        admin_ids = await db.list_moderator_telegram_ids(conn)
        if not admin_ids:
            await update.message.reply_text("Tidak ada admin yang terdaftar.")
            return
            
        lines = [f"<b>Daftar Admin & Owner ({len(admin_ids)}):</b>"]
        for tid in admin_ids:
            u_row = await user_row(conn, db, tid)
            if u_row:
                username = f"@{u_row['username']}" if u_row["username"] else u_row["first_name"]
                role = u_row["role"]
                lines.append(f"• <code>{tid}</code> - {username} ({role})")
        await update.message.reply_text("\n".join(lines))
        
    else:
        await update.message.reply_text("Sub-perintah tidak dikenali. Ketik /users untuk melihat menu.")

async def cmd_kick(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    
    uid = update.effective_user.id
    conn = _conn(context)
    db = context.application.bot_data["db"]
    
    u_row = await user_row(conn, db, uid)
    if not u_row:
        return
        
    role = u_row["role"]
    prof = profile_from_row(u_row)
    is_sekre = profile_has_capability(prof, "sekre")
    if not (is_admin_elevated(uid) or is_sekre):
        await update.message.reply_text("⛔ Anda tidak memiliki izin untuk menggunakan perintah ini.")
        return
        
    text = (update.message.text or update.message.caption or "").strip()
    parts = text.split(maxsplit=1)
    
    target_ids = []
    seen_fallbacks: dict[str, int] = {}
    
    if update.message.reply_to_message and update.message.reply_to_message.from_user:
        target_ids.append((update.message.reply_to_message.from_user.id, "Reply"))
    elif len(parts) > 1:
        clean_args = parts[1].replace(",", " ")
        target_args = clean_args.split()
        for arg in target_args:
            arg = arg.strip()
            if not arg: continue
            
            t_row = await db.get_user_by_username_or_id(conn, arg)
            if t_row:
                target_ids.append((t_row["telegram_id"], arg))
            elif arg.isdigit():
                target_ids.append((int(arg), arg))
            else:
                # Coba cari di group_seen_users
                if arg.startswith("@"):
                    username = arg.lstrip("@").lower()
                    if not username:
                        target_ids.append((None, arg))
                        continue
                    cur = await conn.execute(
                        """
                        SELECT telegram_id, MAX(last_seen_at) AS last_seen
                        FROM group_seen_users
                        WHERE lower(username) = ?
                        GROUP BY telegram_id
                        ORDER BY last_seen DESC
                        LIMIT 2
                        """,
                        (username,)
                    )
                    seen_rows = await cur.fetchall()
                    if len(seen_rows) == 1:
                        target_ids.append((seen_rows[0]["telegram_id"], arg))
                    elif len(seen_rows) > 1:
                        target_ids.append((None, arg))
                        seen_fallbacks[username] = int(seen_rows[0]["telegram_id"])
                    else:
                        target_ids.append((None, arg))
                else:
                    target_ids.append((None, arg))
    
    if not target_ids:
        await update.message.reply_text("❌ Target tidak ditemukan. Gunakan: /kick @username, ID Telegram, atau reply pesannya.")
        return
        
    unresolved_usernames = [
        arg for tid, arg in target_ids if not tid and arg and arg.startswith("@") and arg.lstrip("@")
    ]
    if unresolved_usernames:
        try:
            if hasattr(db, "resolve_usernames_via_ipc"):
                resolved_dict = await db.resolve_usernames_via_ipc(
                    conn, unresolved_usernames, max_wait_seconds=5.0
                )
            else:
                action_payload = "RESOLVE:" + ",".join([u.lstrip("@") for u in unresolved_usernames])
                req_id = await db.create_userbot_request(conn, "0", action_payload)
                resolved_dict = {}
                for _ in range(10): # wait max 5 seconds
                    await asyncio.sleep(0.5)
                    req_row = await db.get_userbot_request(conn, req_id)
                    if req_row and req_row["status"] == "DONE":
                        resolved_dict = json.loads(req_row["result"])
                        break
                    elif req_row and req_row["status"] == "ERROR":
                        break
            
            if resolved_dict:
                cleaned_resolved = {
                    str(k).lstrip("@").lower(): int(v)
                    for k, v in resolved_dict.items()
                    if v is not None
                }
                cleared_any = False
                for i in range(len(target_ids)):
                    tid, arg = target_ids[i]
                    if not tid and arg and arg.startswith("@"):
                        username = arg.lstrip("@").lower()
                        if username in cleaned_resolved:
                            resolved_tid = cleaned_resolved[username]
                            target_ids[i] = (resolved_tid, arg)
                            if username in seen_fallbacks and hasattr(db, "_clear_stale_username"):
                                await db._clear_stale_username(
                                    conn,
                                    resolved_tid,
                                    username,
                                    clear_users=True,
                                    clear_group_seen=True,
                                )
                                cleared_any = True
                if cleared_any:
                    await conn.commit()
        except Exception:
            pass

    if seen_fallbacks:
        for i in range(len(target_ids)):
            tid, arg = target_ids[i]
            if not tid and arg and arg.startswith("@"):
                username = arg.lstrip("@").lower()
                if username in seen_fallbacks:
                    target_ids[i] = (seen_fallbacks[username], arg)
        
    valid_targets = []
    not_found = []
    admin_targets = []
    
    for tid, arg in target_ids:
        if not tid:
            not_found.append(arg)
            continue
            
        t_row = await user_row(conn, db, tid)
        if not t_row:
            t_name = arg if arg else f"User {tid}"
            t_role = "unknown"
        else:
            t_name = t_row["first_name"]
            t_role = t_row["role"]
            
        if is_admin_elevated(tid) or t_role == ROLE_OWNER:
            admin_targets.append(t_name)
            continue
            
        valid_targets.append({"id": tid, "name": t_name})
        
    total_requested = len(valid_targets) + len(not_found) + len(admin_targets)
    is_group = update.effective_chat.type in ("group", "supergroup")
    
    if is_group:
        chat_id = update.effective_chat.id
        
        if total_requested == 1 and len(valid_targets) == 1:
            await _do_kick(update, context, chat_id, valid_targets[0]["id"], valid_targets[0]["name"], is_group)
        else:
            if not valid_targets:
                summary = "❌ Tidak ada target yang valid untuk dikeluarkan.\n"
            else:
                summary = "📋 <b>Rekap /kick:</b>\n"
                
            success = []
            failed = []
            for target in valid_targets:
                res = await _do_kick(update, context, chat_id, target["id"], target["name"], is_group, silent=True)
                if res:
                    success.append(target["name"])
                else:
                    failed.append(target["name"])
                    
            if success:
                summary += f"✅ Berhasil ({len(success)}): {', '.join(success)}\n"
            if failed:
                summary += f"❌ Gagal ({len(failed)}): {', '.join(failed)}\n"
            if not_found:
                summary += f"❓ Tidak Ditemukan ({len(not_found)}): {', '.join(not_found)}\n"
            if admin_targets:
                summary += f"⛔ Ditolak (Admin): {', '.join(admin_targets)}\n"
                
            await context.bot.send_message(chat_id=chat_id, text=summary, parse_mode="HTML")
    else:
        # PM case
        all_groups = await db.list_active_bot_chats(conn)
        if not all_groups:
            await update.message.reply_text("⚠️ Bot belum dimasukkan ke grup manapun.")
            return

        if len(valid_targets) > 1 or total_requested > 1:
            await update.message.reply_text("⛔ Fitur multi-kick lewat PM untuk multi-grup tidak didukung. Tolong gunakan perintah ini langsung di dalam grup.")
            return
            
        if not valid_targets:
            summary = ""
            if not_found:
                summary += f"❓ Tidak Ditemukan ({len(not_found)}): {', '.join(not_found)}\n"
            if admin_targets:
                summary += f"⛔ Ditolak (Admin): {', '.join(admin_targets)}\n"
            await update.message.reply_text(summary or "❌ Target tidak valid.", parse_mode="HTML")
            return

        target = valid_targets[0]
        async def _check_member(c_id: int):
            try:
                m = await context.bot.get_chat_member(chat_id=c_id, user_id=target["id"])
                return m.status not in ("left", "kicked")
            except Exception:
                return False

        checks = await asyncio.gather(*[_check_member(c_id) for c_id, _ in all_groups])
        target_groups = [all_groups[i] for i, in_group in enumerate(checks) if in_group]

        if not target_groups:
            await update.message.reply_text(
                f"⚠️ <b>{html.escape(target['name'])}</b> tidak ditemukan di grup manapun yang terhubung dengan bot.",
                parse_mode="HTML"
            )
            return

        keyboard = []
        for c_id, c_title in target_groups:
            keyboard.append([InlineKeyboardButton(c_title, callback_data=f"kick:{c_id}:{target['id']}")])
        keyboard.append([InlineKeyboardButton("Batal", callback_data="kick:cancel:0")])
        reply_markup = InlineKeyboardMarkup(keyboard)
        
        await update.message.reply_text(
            f"Pilih grup tempat kamu ingin mengeluarkan <b>{html.escape(target['name'])}</b>:",
            reply_markup=reply_markup,
            parse_mode="HTML"
        )

async def _do_kick(update: Update, context: ContextTypes.DEFAULT_TYPE, chat_id: int, target_id: int, target_name: str, is_group: bool, silent: bool = False) -> bool:
    try:
        await context.bot.ban_chat_member(chat_id=chat_id, user_id=target_id)
        await context.bot.unban_chat_member(chat_id=chat_id, user_id=target_id)
        
        caller_name = update.effective_user.first_name
        
        if not silent:
            if is_group:
                await context.bot.send_message(
                    chat_id=chat_id,
                    text=f"🚨 <b>{html.escape(target_name)}</b> telah dikeluarkan dari grup oleh <b>{html.escape(caller_name)}</b>.",
                    parse_mode="HTML"
                )
            else:
                await update.effective_message.reply_text(f"✅ Berhasil mengeluarkan <b>{html.escape(target_name)}</b> dari grup.", parse_mode="HTML")
                if OWNER_ID and OWNER_ID != update.effective_user.id:
                    try:
                        await context.bot.send_message(
                            chat_id=OWNER_ID,
                            text=f"ℹ️ <b>{html.escape(caller_name)}</b> telah mengeluarkan <b>{html.escape(target_name)}</b> dari grup melalui PM.",
                            parse_mode="HTML"
                        )
                    except Exception:
                        pass
        return True
    except Exception as e:
        if not silent:
            await update.effective_message.reply_text(f"❌ Gagal mengeluarkan target. Bot mungkin bukan admin di grup tersebut.\n\nError: {e}")
        return False

async def on_kick_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if not query:
        return
        
    data = query.data
    parts = data.split(":")
    if len(parts) != 3:
        return
        
    action, chat_id_str, target_id_str = parts[0], parts[1], parts[2]
    
    if action != "kick":
        return
        
    await query.answer()
    
    if chat_id_str == "cancel":
        await query.edit_message_text("❌ Dibatalkan.")
        return
        
    try:
        chat_id = int(chat_id_str)
        target_id = int(target_id_str)
    except ValueError:
        return
        
    conn = _conn(context)
    db = context.application.bot_data["db"]

    caller_id = query.from_user.id
    caller_row = await user_row(conn, db, caller_id)
    caller_prof = profile_from_row(caller_row) if caller_row else {}
    is_sekre = profile_has_capability(caller_prof, "sekre")
    if not (is_admin_elevated(caller_id) or is_sekre):
        await query.edit_message_text("⛔ Anda tidak memiliki izin untuk melakukan tindakan ini.")
        return

    t_row = await user_row(conn, db, target_id)
    t_name = t_row["first_name"] if t_row else "User"
    
    await query.edit_message_text("Memproses...")
    await _do_kick(update, context, chat_id, target_id, t_name, is_group=False)

async def cmd_kicknot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message or not update.effective_chat:
        return
    
    if update.effective_chat.type not in ("group", "supergroup"):
        await update.message.reply_text("/kicknot hanya bisa dipakai di grup.")
        return

    conn = _conn(context)
    db = _db(context)
    actor = update.effective_user.id
    
    row = await user_row(conn, db, actor)
    if not row or row["role"] not in (ROLE_OWNER, ROLE_ADMIN):
        await update.message.reply_text("⛔ Hanya Owner dan Admin yang bisa menggunakan perintah ini.")
        return

    if not context.args:
        await update.message.reply_text("Gunakan format: /kicknot <role1> <role2>... (contoh: /kicknot internal student)")
        return
        
    allowed_roles = [r.lower() for r in context.args]
    # Always protect owner and admin
    if ROLE_OWNER not in allowed_roles:
        allowed_roles.append(ROLE_OWNER)
    if ROLE_ADMIN not in allowed_roles:
        allowed_roles.append(ROLE_ADMIN)

    chat_id = update.effective_chat.id
    chat_id_str = str(chat_id)
    
    wait_msg = await update.message.reply_text("⏳ Mengambil daftar member dari userbot...")
    
    userbot_ids = []
    success = False
    try:
        req_id = await db.create_userbot_request(conn, chat_id_str, "GET_MEMBERS")
        
        for _ in range(10):
            await asyncio.sleep(1)
            req_row = await db.get_userbot_request(conn, req_id)
            if req_row and req_row["status"] == "DONE":
                try:
                    userbot_ids = json.loads(req_row["result"])
                    success = True
                except Exception:
                    pass
                break
            elif req_row and req_row["status"] == "ERROR":
                break
    except Exception as e:
        import logging
        logging.getLogger(__name__).error(f"Userbot request failed in kicknot: {e}")
        
    if not success or not userbot_ids:
        await wait_msg.edit_text("❌ Gagal mengambil daftar member dari grup. Pastikan userbot aktif.")
        return
        
    await wait_msg.edit_text(f"⏳ Mengecek {len(userbot_ids)} member... Jangan mengirim pesan lain agar tidak rate limit.")
    
    kicked_count = 0
    failed_count = 0
    last_error = ""
    
    for uid in userbot_ids:
        # Don't kick the bot itself
        if uid == context.bot.id:
            continue
            
        # Get user role from db
        u_row = await user_row(conn, db, uid)
        u_role = u_row["role"] if u_row else "unknown"
        
        if u_role not in allowed_roles:
            try:
                await context.bot.ban_chat_member(chat_id=chat_id, user_id=uid)
                await context.bot.unban_chat_member(chat_id=chat_id, user_id=uid)
                kicked_count += 1
                await asyncio.sleep(0.5) # Avoid rate limits
            except Exception as e:
                failed_count += 1
                last_error = str(e)
                
    result_text = f"✅ <b>Rekap /kicknot:</b>\n"
    result_text += f"- Berhasil dikeluarkan: {kicked_count} orang\n"
    result_text += f"- Gagal (atau admin grup): {failed_count} orang\n"
    result_text += f"- Pengecualian Role: {', '.join(allowed_roles)}"
    
    if failed_count > 0 and last_error:
        result_text += f"\n\n<i>⚠️ Error Terakhir: {html.escape(last_error)}</i>"
    
    await wait_msg.edit_text(result_text, parse_mode="HTML")


async def cmd_detail(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    profile = profile_from_row(row) if row else {}
    dean_mode = can_daftar_as_dean(row["role"], profile) if row else False
    dean_fid = dean_faculty_id(profile) if dean_mode else ""
    lec_mode = can_daftar_as_lecturer(row["role"], profile) if row else False
    lec_cids = lecturer_class_ids(profile) if lec_mode else []

    if not row or not (can_report(row["role"], profile) or dean_mode or lec_mode):
        await update.message.reply_text("Hanya admin, owner, dekan, atau dosen/coach.")
        return
    if not context.args:
        await update.message.reply_text("Gunakan format seperti /daftar, contoh: /detail all, /detail shishya, /detail charya")
        return

    kind = context.args[0].lower()
    cur = await conn.execute(
        "SELECT telegram_id, username, first_name, last_name, role, profile_json FROM users"
    )
    all_rows = await cur.fetchall()
    
    parsed_users = []
    
    def push_row(r, p: dict) -> None:
        name = (p.get("full_name") or f"{r['first_name'] or ''} {r['last_name'] or ''}".strip() or "—")
        bdate = p.get("birth_date") or ""
        muse = p.get("muse") or "—"
        dist = days_until_next_birthday(bdate)
        parsed_users.append({
            "tid": r["telegram_id"],
            "name": name,
            "username": r["username"],
            "bdate": bdate,
            "muse": muse,
            "dist": dist
        })

    title = "Detail Pengguna"
    if kind == "charya":
        for r in all_rows:
            if r["role"] in (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL):
                push_row(r, json.loads(r["profile_json"] or "{}"))
    elif kind == "all":
        for r in all_rows:
            push_row(r, json.loads(r["profile_json"] or "{}"))
    elif kind == "shishya":
        for r in all_rows:
            if r["role"] in (ROLE_STUDENT, ROLE_BEM):
                push_row(r, json.loads(r["profile_json"] or "{}"))
    elif kind == "pravesi":
        for r in all_rows:
            if r["role"] == ROLE_MABA:
                push_row(r, json.loads(r["profile_json"] or "{}"))
    elif kind == "publik":
        for r in all_rows:
            if r["role"] == ROLE_PUBLIC:
                push_row(r, json.loads(r["profile_json"] or "{}"))
    elif kind in ("charyarthi", "calon", "pelamar"):
        title = "Detail Chāryārthī (Pendaftar Staf)"
        for r in all_rows:
            if r["role"] == ROLE_CHARYARTHI:
                push_row(r, json.loads(r["profile_json"] or "{}"))
    elif kind == "dosen":
        for r in all_rows:
            if r["role"] in (ROLE_INTERNAL, ROLE_ADMIN, ROLE_OWNER):
                p = json.loads(r["profile_json"] or "{}")
                if (
                    profile_has_capability(p, "major_classes")
                    or profile_has_capability(p, "general_classes")
                    or profile_has_capability(p, "club_enrolled")
                ):
                    push_row(r, p)
    else:
        await update.message.reply_text("Format tidak dikenali. Ketik /detail all, shishya, charya, charyarthi, pravesi, atau publik.")
        return

    is_global_admin = row["role"] in (ROLE_OWNER, ROLE_ADMIN)
    was_filtered = False
    original_match_count = len(parsed_users)

    apply_scope = not is_global_admin and ((dean_mode and dean_fid) or (lec_mode and lec_cids))
    if apply_scope:
        if kind in ("publik", "charyarthi", "calon", "pelamar"):
            apply_scope = False
        elif lec_mode and not (dean_mode and dean_fid) and kind in ("dosen", "charya", "purna"):
            apply_scope = False

    if apply_scope:
        was_filtered = True
        kept = []
        for u in parsed_users:
            r = next((x for x in all_rows if x["telegram_id"] == u["tid"]), None)
            if not r:
                continue
            p = json.loads(r["profile_json"] or "{}")
            r_role = r.get("role", "")
            
            in_scope = False
            if dean_mode and dean_fid and user_in_dean_faculty_scope(p, dean_fid, role=r_role):
                in_scope = True
            if not in_scope and lec_mode and lec_cids and user_in_lecturer_scope(p, lec_cids, role=r_role):
                in_scope = True
                
            if in_scope:
                kept.append(u)
        parsed_users = kept

    if not parsed_users:
        if was_filtered and original_match_count > 0:
            scope_items = []
            if dean_mode and dean_fid:
                scope_items.append(f"Fakultas: {choice_label('faculties', dean_fid)}")
            if lec_mode and lec_cids:
                c_lbls = [choice_label('classes', c) for c in lec_cids]
                scope_items.append(f"Kelas Ajar: {', '.join(c_lbls)}")
            scope_str = " | ".join(scope_items) if scope_items else "Lingkup wewenang Anda"
            msg = (
                f"<b>{title}</b>\n\n"
                f"⚠️ <i>Tidak ada pengguna di dalam lingkup wewenang Anda.</i>\n\n"
                f"💡 <b>Catatan:</b> Data ini ada di sistem ({original_match_count} pengguna), "
                f"namun Anda dibatasi hanya untuk melihat pengguna di lingkup Anda ({scope_str})."
            )
            await update.message.reply_text(msg)
            return
        await update.message.reply_text(f"{title}\n\nKosong.")
        return
        
    # Sort by closest birthday
    parsed_users.sort(key=lambda x: x["dist"])
    
    out_lines = []
    idx = 1
    for u in parsed_users:
        un = u['username']
        un_str = f" — @{html.escape(un)}" if un else " — (tanpa username)"
        bdate_str = html.escape(u['bdate']) if u['bdate'] else "—"
        out_lines.append(f"{idx}. {html.escape(u['name'])}{un_str}\n   {bdate_str} - {html.escape(u['muse'])}")
        idx += 1

    await db.add_audit(conn, update.effective_user.id, "detail", f"{kind} count={len(parsed_users)}")
    await _reply_daftar_chunks(update, title, out_lines)


async def cmd_reload(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    uid = update.effective_user.id
    row = await user_row(_conn(context), _db(context), uid)
    if not (is_owner(uid) or (row and row.get("role") == ROLE_OWNER)):
        await update.message.reply_text("Tidak diizinkan. Hanya owner yang dapat me-reload bot.")
        return

    import os, json, subprocess, sys
    msg = await update.message.reply_text("Memulai ulang bot...")
    try:
        with open(".restart.json", "w") as f:
            json.dump({"chat_id": msg.chat_id, "message_id": msg.message_id}, f)
    except Exception:
        pass

    # 1. Coba restart via systemctl secara non-interaktif (-n agar tidak memblokir jika butuh password)
    try:
        res = subprocess.run(["sudo", "-n", "systemctl", "restart", "botdhru"], capture_output=True, timeout=5)
        if res.returncode == 0:
            return
    except Exception:
        pass

    # 2. Fallback jika sudo butuh password: restart in-place via os.execv (tanpa root/sudo)
    try:
        os.execv(sys.executable, [sys.executable] + sys.argv)
    except Exception as e:
        await msg.edit_text(f"Gagal me-reload bot secara otomatis: {e}\nSilakan restart manual melalui VPS terminal.")

async def _async_to_thread(func, *args, **kwargs):
    try:
        return await asyncio.to_thread(func, *args, **kwargs)
    except RuntimeError as e:
        if "no running event loop" in str(e):
            return func(*args, **kwargs)
        raise


def _exec_git_pull(force: bool = False) -> str:
    import subprocess, os
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    if force:
        subprocess.run(
            ["git", "fetch", "origin"],
            capture_output=True,
            text=True,
            timeout=30,
            env=env,
            check=True
        )
        res = subprocess.run(
            ["git", "reset", "--hard", "origin/main"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=True
        )
        return f"Force pull / reset ke origin/main berhasil:\n{res.stdout.strip()}"

    res = subprocess.run(
        ["git", "pull"],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        check=True
    )
    return res.stdout.strip() or "Berhasil, namun tidak ada output."


def _exec_git_push(commit_msg: str) -> str:
    import subprocess, os
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"

    # 1. Cek git status apakah ada file yang berubah atau belum ditrack
    status_res = subprocess.run(
        ["git", "status", "--porcelain"],
        capture_output=True,
        text=True,
        timeout=15,
        env=env,
        check=True
    )
    status_out = status_res.stdout.strip()

    commit_out = ""
    if status_out:
        # Stage all changes
        subprocess.run(
            ["git", "add", "-A"],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=True
        )
        # Commit dengan fallback user.name & user.email agar tidak error jika VPS belum di-config
        commit_res = subprocess.run(
            [
                "git",
                "-c", "user.name=Dhruva Bot",
                "-c", "user.email=bot@dhruva.internal",
                "commit",
                "-m", commit_msg
            ],
            capture_output=True,
            text=True,
            timeout=15,
            env=env,
            check=True
        )
        commit_out = commit_res.stdout.strip() + "\n"

    # 2. Sinkronkan commit remote terbaru (--rebase) agar push tidak tertolak ('fetch first')
    try:
        subprocess.run(
            ["git", "pull", "--rebase"],
            capture_output=True,
            text=True,
            timeout=25,
            env=env
        )
    except Exception:
        pass

    # 3. Jalankan git push (tambahkan buffer 500MB agar tidak error 502 Bad Gateway saat push payload)
    gh_token = os.getenv("GITHUB_TOKEN", "").strip()
    push_cmd = ["git", "-c", "http.postBuffer=524288000", "push"]

    if gh_token:
        # Sisipkan token ke URL jika origin adalah HTTPS GitHub
        rem_res = subprocess.run(
            ["git", "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=10,
            env=env
        )
        rem_url = rem_res.stdout.strip()
        if "github.com" in rem_url and "@" not in rem_url and rem_url.startswith("https://"):
            auth_url = rem_url.replace("https://", f"https://{gh_token}@")
            push_cmd = ["git", "-c", "http.postBuffer=524288000", "push", auth_url, "HEAD"]

    push_res = subprocess.run(
        push_cmd,
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
        check=True
    )
    push_out = push_res.stdout.strip() or push_res.stderr.strip() or "Push berhasil tanpa output tambahan."

    final_output = f"{commit_out}{push_out}".strip()
    if gh_token:
        final_output = final_output.replace(gh_token, "***")
    return final_output or "Berhasil push, repositori sudah up-to-date."


async def cmd_pull(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    uid = update.effective_user.id
    row = await user_row(_conn(context), _db(context), uid)
    if not (is_owner(uid) or (row and row.get("role") == ROLE_OWNER)):
        await update.message.reply_text("Tidak diizinkan. Hanya owner yang dapat melakukan git pull.")
        return

    import subprocess
    parts = (update.message.text or "").split()
    is_force = len(parts) > 1 and parts[1].lower() in ("force", "reset", "hard")

    msg = await update.message.reply_text("Sedang menarik pembaruan..." if not is_force else "Sedang melakukan force pull / reset ke origin/main...")
    try:
        output = await _async_to_thread(_exec_git_pull, is_force)
        await msg.edit_text(f"<pre>{html.escape(str(output))}</pre>", parse_mode="HTML")
    except subprocess.CalledProcessError as e:
        error_output = e.stderr.strip() or e.stdout.strip() or "Terjadi kesalahan yang tidak diketahui."
        tip = "\n\n💡 <i>Tip: Jika riwayat git di server berbeda, ketik <code>/pull force</code> untuk menyelaraskan paksa ke GitHub.</i>" if not is_force else ""
        await msg.edit_text(f"Gagal melakukan git pull:\n<pre>{html.escape(str(error_output))}</pre>{tip}", parse_mode="HTML")
    except Exception as e:
        await msg.edit_text(f"Terjadi kesalahan sistem:\n<pre>{html.escape(str(e))}</pre>", parse_mode="HTML")


async def cmd_push(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    uid = update.effective_user.id
    row = await user_row(_conn(context), _db(context), uid)
    if not (is_owner(uid) or (row and row.get("role") == ROLE_OWNER)):
        await update.message.reply_text("Tidak diizinkan. Hanya owner yang dapat melakukan git push.")
        return

    import subprocess
    parts = (update.message.text or "").split(maxsplit=1)
    commit_msg = parts[1].strip() if len(parts) > 1 and parts[1].strip() else f"sync: auto-sync VPS data ({format_local_time(time.time())})"

    msg = await update.message.reply_text("Sedang memeriksa status repositori & melakukan push...")
    try:
        final_output = await _async_to_thread(_exec_git_push, commit_msg)
        await msg.edit_text(f"✅ <b>Git Push Berhasil:</b>\n<pre>{html.escape(str(final_output))}</pre>", parse_mode="HTML")
    except subprocess.CalledProcessError as e:
        import os
        gh_token = os.getenv("GITHUB_TOKEN", "").strip()
        error_output = e.stderr.strip() or e.stdout.strip() or "Terjadi kesalahan yang tidak diketahui."
        if gh_token:
            error_output = error_output.replace(gh_token, "***")
        await msg.edit_text(f"❌ <b>Gagal melakukan git push:</b>\n<pre>{html.escape(str(error_output))}</pre>", parse_mode="HTML")
    except Exception as e:
        await msg.edit_text(f"❌ <b>Terjadi kesalahan sistem:</b>\n<pre>{html.escape(str(e))}</pre>", parse_mode="HTML")

async def build_greeting_help_text(
    conn: aiosqlite.Connection,
    db: Database,
    user_id: int,
    is_bot_admin: bool,
    context: ContextTypes.DEFAULT_TYPE | None = None,
    is_private_chat: bool = False,
    current_chat: Chat | None = None,
) -> str:
    text = (
        "ℹ️ <b>Panduan Pesan Selamat Datang (/setgreeting)</b>\n\n"
        "<b>Format Penggunaan:</b>\n"
        "• <b>Di dalam grup:</b>\n"
        "  <code>/setgreeting &lt;pesan&gt;</code> (mengatur grup saat ini)\n"
        "  <code>/setgreeting off</code> (mematikan greeting di grup saat ini)\n"
        "• <b>Remote (dari PM Bot atau grup lain):</b>\n"
        "  <code>/setgreeting &lt;chat_id&gt; &lt;pesan&gt;</code>\n"
        "  <code>/setgreeting &lt;chat_id&gt; off</code>\n"
        "• <b>Cek pesan aktif:</b>\n"
        "  <code>/greeting</code> (di grup) atau <code>/greeting &lt;chat_id&gt;</code>\n\n"
        "<b>Format Teks & Gaya Tulisan:</b>\n"
        "• <b>Bawaan Telegram:</b> Anda bisa langsung memblok teks di aplikasi Telegram lalu memilih <b>Tebal</b>, <i>Miring</i>, <u>Garis Bawah</u>, <s>Coret</s>, Spoiler, atau Tambah Link tautan.\n"
        "• <b>Tag HTML Telegram:</b>\n"
        "  - Tebal: <code>&lt;b&gt;teks&lt;/b&gt;</code>\n"
        "  - Miring: <code>&lt;i&gt;teks&lt;/i&gt;</code>\n"
        "  - Garis bawah: <code>&lt;u&gt;teks&lt;/u&gt;</code>\n"
        "  - Coret: <code>&lt;s&gt;teks&lt;/s&gt;</code>\n"
        "  - Link: <code>&lt;a href=\"https://...\"&gt;label&lt;/a&gt;</code>\n"
        "  - Monospace: <code>&lt;code&gt;teks&lt;/code&gt;</code>\n"
        "  - Spoiler: <code>&lt;tg-spoiler&gt;teks&lt;/tg-spoiler&gt;</code>\n\n"
        "<b>Placeholder yang Didukung:</b>\n"
        "• <code>{name}</code> atau <code>{full_name}</code> - Nama lengkap member baru\n"
        "• <code>{first_name}</code> - Nama depan\n"
        "• <code>{last_name}</code> - Nama belakang\n"
        "• <code>{username}</code> atau <code>@{username}</code> - @username (jika tidak ada akan otomatis diganti nama)\n"
        "• <code>{mention}</code> - Tag/mention langsung ke profil member (klikable)\n"
        "• <code>{chat_title}</code> - Nama grup saat ini\n"
        "• <code>{id}</code> - Telegram User ID member baru\n\n"
        "<b>Contoh Pesan:</b>\n"
        "<code>/setgreeting Halo {mention}! 👋\n"
        "Selamat datang di <b>{chat_title}</b>.\n"
        "Silakan baca aturan di <a href=\"https://t.me/c/123/1\">Pesan Tersemat</a> ya!</code>\n"
    )

    if not is_private_chat and current_chat:
        t_esc = html.escape(current_chat.title or "Grup")
        text += f"\n<b>📌 Grup Saat Ini:</b> <b>{t_esc}</b> (<code>{current_chat.id}</code>)\n"
    elif is_private_chat:
        if is_bot_admin:
            chats = await db.list_active_bot_chats(conn, chat_type="group")
            if chats:
                group_lines = [
                    f"• <b>{html.escape(title or 'Grup')}</b>: <code>{cid}</code>"
                    for cid, title in chats[:15]
                ]
                text += "\n<b>📋 Daftar Grup yang Terdaftar di Bot:</b>\n" + "\n".join(group_lines) + "\n"
        else:
            text += (
                "\n<b>💡 Tips Pengaturan Remote:</b>\n"
                "Untuk mengatur pesan sambutan grup Anda dari obrolan pribadi ini, gunakan:\n"
                "<code>/setgreeting &lt;chat_id&gt; &lt;pesan&gt;</code>\n"
                "<i>(Pastikan Anda adalah Admin/Creator di grup target dan bot telah ditambahkan ke grup tersebut).</i>\n"
            )

    return text


async def cmd_set_greeting(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message or not update.effective_chat:
        return

    chat = update.effective_chat
    user = update.effective_user
    conn = _conn(context)
    db = _db(context)

    row = await user_row(conn, db, user.id)
    is_bot_admin = (row and row["role"] in (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL)) or is_owner(user.id)

    args_str, has_native_formatting = extract_greeting_source_from_message(update.message)

    if not args_str or args_str.lower() in ("help", "bantuan", "?"):
        help_msg = await build_greeting_help_text(
            conn, db, user.id, is_bot_admin, context,
            is_private_chat=(chat.type == "private"), current_chat=chat
        )
        await update.message.reply_text(help_msg, parse_mode="HTML")
        return

    first_token = args_str.split(None, 1)[0]
    target_chat_id = None
    greeting_input = args_str

    try:
        val = int(first_token)
        # Supergroup/channel starts with -100 or standard group IDs <= -1000000
        if val <= -1000000 or str(val).startswith("-100"):
            target_chat_id = val
            greeting_input = args_str.split(None, 1)[1].strip() if len(args_str.split(None, 1)) > 1 else ""
    except ValueError:
        target_chat_id = None

    if target_chat_id is None:
        if chat.type in ("group", "supergroup"):
            target_chat_id = chat.id
            greeting_input = args_str
        else:
            await update.message.reply_text(
                "⚠️ Di <b>Private Chat</b>, mohon sertakan ID grup tujuan:\n\n"
                "• <code>/setgreeting &lt;chat_id&gt; &lt;pesan&gt;</code>\n"
                "• <code>/setgreeting &lt;chat_id&gt; off</code>\n\n"
                "<i>Ketik <code>/setgreeting help</code> untuk panduan lengkap & daftar ID grup.</i>",
                parse_mode="HTML"
            )
            return

    if not greeting_input:
        await update.message.reply_text(
            f"⚠️ Anda belum menyertakan pesan selamat datang atau kata <code>off</code> untuk grup <code>{target_chat_id}</code>.\n\n"
            f"Contoh:\n"
            f"• <code>/setgreeting {target_chat_id} Halo {{name}}!</code>\n"
            f"• <code>/setgreeting {target_chat_id} off</code>",
            parse_mode="HTML"
        )
        return

    # Check permission for target_chat_id
    is_authorized = is_bot_admin
    if not is_authorized:
        try:
            member = await context.bot.get_chat_member(target_chat_id, user.id)
            if member.status in ("creator", "administrator"):
                is_authorized = True
        except Exception as e:
            log.debug("Failed get_chat_member for %s in %s: %s", user.id, target_chat_id, e)

    if not is_authorized:
        await update.message.reply_text(
            "❌ Anda tidak memiliki izin untuk mengatur pesan selamat datang di grup ini.\n"
            "<i>(Khusus Admin/Creator grup tersebut atau Bot Admin).</i>",
            parse_mode="HTML"
        )
        return

    # Resolve chat title (fresh from chat if in current group)
    chat_title = None
    if chat.id == target_chat_id and chat.title:
        chat_title = chat.title
    else:
        chat_info = await db.get_bot_chat(conn, target_chat_id)
        if chat_info and chat_info["title"]:
            chat_title = chat_info["title"]
        else:
            try:
                tg_c = await context.bot.get_chat(target_chat_id)
                chat_title = tg_c.title or str(target_chat_id)
            except Exception:
                chat_title = f"Grup {target_chat_id}"

    # Handle OFF
    if greeting_input.lower() == "off":
        await db.update_greeting_message(conn, target_chat_id, None, title=chat_title)
        await update.message.reply_text(
            f"✅ Pesan selamat datang <b>dimatikan</b> untuk grup <b>{html.escape(chat_title)}</b> (<code>{target_chat_id}</code>).",
            parse_mode="HTML"
        )
        return

    # Process formatting & sanitization
    if has_native_formatting:
        sanitized = greeting_input
    else:
        # If no manual HTML tags, safely auto-escape all characters (handles <3, bare &, etc.)
        has_html_tags = bool(HTML_TAG_PATTERN.search(greeting_input))
        if not has_html_tags:
            sanitized = html.escape(greeting_input)
        else:
            sanitized = sanitize_telegram_html(greeting_input)

    is_valid, err_msg = validate_greeting_html(sanitized)
    if not is_valid:
        await update.message.reply_text(
            f"❌ <b>Format pesan selamat datang tidak valid:</b>\n"
            f"• {err_msg}\n\n"
            f"<i>Pastikan tag HTML Anda tertutup dengan benar. Ketik <code>/setgreeting help</code> untuk panduan format.</i>",
            parse_mode="HTML"
        )
        return

    # Save to database
    await db.update_greeting_message(conn, target_chat_id, sanitized, title=chat_title)

    # Preview with safe fallback
    preview = render_greeting_message(sanitized, user, chat_title)
    preview_text = (
        f"✅ <b>Pesan selamat datang berhasil diatur untuk grup:</b>\n"
        f"<b>{html.escape(chat_title)}</b> (<code>{target_chat_id}</code>)\n\n"
        f"<b>Pratinjau Tampilan:</b>\n"
        f"────────────────────\n"
        f"{preview}\n"
        f"────────────────────"
    )
    try:
        await update.message.reply_text(preview_text, parse_mode="HTML")
    except Exception as e:
        log.warning("Gagal mengirim pratinjau HTML /setgreeting di chat %s: %s", chat.id, e)
        await update.message.reply_text(
            f"✅ <b>Pesan selamat datang berhasil diatur untuk grup:</b>\n"
            f"<b>{html.escape(chat_title)}</b> (<code>{target_chat_id}</code>)\n\n"
            f"<b>Template Tersimpan:</b>\n"
            f"<code>{html.escape(sanitized)}</code>\n\n"
            f"<i>(Catatan: Pratinjau langsung tidak dapat dirender Telegram karena formatting: {html.escape(str(e))})</i>",
            parse_mode="HTML"
        )


async def cmd_greeting(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message or not update.effective_chat:
        return

    chat = update.effective_chat
    user = update.effective_user
    conn = _conn(context)
    db = _db(context)

    raw_text = (update.message.text or update.message.caption or "").strip()
    cmd_parts = raw_text.split(None, 1)
    target_arg = cmd_parts[1].strip() if len(cmd_parts) > 1 else ""

    target_chat_id = None
    if target_arg:
        try:
            val = int(target_arg.split()[0])
            if val <= -1000000 or str(val).startswith("-100"):
                target_chat_id = val
        except ValueError:
            target_chat_id = None

    if target_chat_id is None:
        if chat.type in ("group", "supergroup"):
            target_chat_id = chat.id
        else:
            await update.message.reply_text(
                "⚠️ Di <b>Private Chat</b>, sertakan ID grup yang ingin dicek:\n"
                "<code>/greeting &lt;chat_id&gt;</code>\n\n"
                "<i>Ketik <code>/setgreeting help</code> untuk melihat panduan.</i>",
                parse_mode="HTML"
            )
            return

    # Check permission if remote
    row = await user_row(conn, db, user.id)
    is_bot_admin = (row and row["role"] in (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL)) or is_owner(user.id)
    if not is_bot_admin and chat.id != target_chat_id:
        try:
            m = await context.bot.get_chat_member(target_chat_id, user.id)
            if m.status in ("left", "kicked"):
                await update.message.reply_text("❌ Anda bukan anggota grup tersebut.")
                return
        except Exception:
            await update.message.reply_text("❌ Tidak dapat memverifikasi keanggotaan Anda di grup tersebut.")
            return

    chat_title = None
    if chat.id == target_chat_id and chat.title:
        chat_title = chat.title

    chat_data = await db.get_bot_chat(conn, target_chat_id)
    if not chat_title:
        chat_title = chat_data["title"] if (chat_data and chat_data["title"]) else None
        if not chat_title:
            try:
                tg_c = await context.bot.get_chat(target_chat_id)
                chat_title = tg_c.title or str(target_chat_id)
            except Exception:
                chat_title = f"Grup {target_chat_id}"

    if chat_data and chat_data["greeting_message"]:
        greeting = chat_data["greeting_message"]
        preview = render_greeting_message(greeting, user, chat_title)
        preview_text = (
            f"ℹ️ <b>Pesan selamat datang aktif untuk grup:</b>\n"
            f"<b>{html.escape(chat_title)}</b> (<code>{target_chat_id}</code>)\n\n"
            f"<b>Teks Asli (Template):</b>\n"
            f"<code>{html.escape(greeting)}</code>\n\n"
            f"<b>Pratinjau Tampilan:</b>\n"
            f"────────────────────\n"
            f"{preview}\n"
            f"────────────────────\n\n"
            f"<i>(Untuk mengubah: ketik /setgreeting. Untuk panduan lengkap: /setgreeting help)</i>"
        )
        try:
            await update.message.reply_text(preview_text, parse_mode="HTML")
        except Exception as e:
            log.warning("Gagal mengirim pratinjau HTML /greeting di chat %s: %s", chat.id, e)
            await update.message.reply_text(
                f"ℹ️ <b>Pesan selamat datang aktif untuk grup:</b>\n"
                f"<b>{html.escape(chat_title)}</b> (<code>{target_chat_id}</code>)\n\n"
                f"<b>Teks Asli (Template):</b>\n"
                f"<code>{html.escape(greeting)}</code>\n\n"
                f"<i>(Catatan: Pratinjau langsung tidak dapat dirender Telegram karena formatting: {html.escape(str(e))})</i>",
                parse_mode="HTML"
            )
    else:
        await update.message.reply_text(
            f"ℹ️ Belum ada pesan selamat datang yang diatur untuk grup <b>{html.escape(chat_title)}</b> (<code>{target_chat_id}</code>).\n\n"
            f"<i>(Untuk mengatur ketik <code>/setgreeting &lt;pesan&gt;</code> atau <code>/setgreeting help</code>)</i>",
            parse_mode="HTML"
        )


async def cmd_export_photos(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
        
    conn = _conn(context)
    db = _db(context)
    
    uid = update.effective_user.id
    row = await user_row(conn, db, uid)
    if not (is_owner(uid) or (row and row.get("role") == ROLE_OWNER)):
        await update.message.reply_text("Perintah ini hanya dapat dijalankan oleh Founder / Owner.")
        return
        
    msg = await update.message.reply_text("Sedang memproses ekspor foto. Mohon tunggu...")
    
    import zipfile
    import tempfile
    import os
    
    zip_path = None
    try:
        cur = await conn.execute("SELECT telegram_id, profile_json, role FROM users")
        rows = await cur.fetchall()
        
        with tempfile.NamedTemporaryFile(delete=False, suffix=".zip") as tmp:
            zip_path = tmp.name
            
        count_photos = 0
            
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for r in rows:
                if not r["profile_json"]:
                    continue
                try:
                    prof = json.loads(r["profile_json"])
                except Exception:
                    continue
                    
                tid = r["telegram_id"]
                name_clean = (prof.get("full_name") or str(tid)).replace(" ", "_").replace("/", "-")
                
                photo_id = prof.get("photo_file_id")
                if photo_id:
                    try:
                        file = await context.bot.get_file(photo_id)
                        byte_arr = await file.download_as_bytearray()
                        role = r["role"]
                        folder = "KIC" if role in ("owner", "admin", "internal") else "KTS"
                        zf.writestr(f"{folder}/{folder}_{tid}_{name_clean}.jpg", bytes(byte_arr))
                        count_photos += 1
                    except Exception as e:
                        log.error(f"Failed to download photo for {tid}: {e}")
                        
        if count_photos == 0:
            await msg.edit_text("Tidak ada data foto yang ditemukan.")
            return
            
        await msg.edit_text(f"Berhasil mengemas {count_photos} foto. Sedang mengirim...")
        
        with open(zip_path, "rb") as f:
            await context.bot.send_document(
                chat_id=update.effective_chat.id,
                document=f,
                filename="Export_Photos.zip",
                caption=f"Export Foto\nTotal: {count_photos}"
            )
            
        await msg.delete()
        
    except Exception as e:
        log.error(f"Export photos error: {e}")
        await msg.edit_text(f"❌ Terjadi kesalahan saat mengekspor: {e}")
    finally:
        if zip_path and os.path.exists(zip_path):
            try:
                os.remove(zip_path)
            except Exception:
                pass


async def _notify_sdm_group_charyarthi_decision(
    context: ContextTypes.DEFAULT_TYPE,
    *,
    accepted: bool,
    target_uid: int,
    applicant_name: str,
    applicant_username: str | None,
    decider_name: str,
    division_label: str | None = None,
) -> None:
    """Kirim notifikasi simpel ke grup SDM (`SDM_GROUP_ID`) saat tombol ACC/Tolak channel diklik."""
    if not SDM_GROUP_ID:
        return
    uname_part = f" (@{html.escape(applicant_username)})" if applicant_username else ""
    name_link = f'<a href="tg://user?id={target_uid}">{html.escape(applicant_name)}</a>{uname_part}'
    decider_esc = html.escape(decider_name)
    if accepted:
        div_esc = html.escape(str(division_label or "-"))
        text = (
            "✅ <b>Chāryārthī Diterima</b>\n"
            f"• Pelamar: {name_link}\n"
            f"• Divisi: <b>{div_esc}</b>\n"
            f"• Oleh: {decider_esc}"
        )
    else:
        text = (
            "❌ <b>Chāryārthī Ditolak</b>\n"
            f"• Pelamar: {name_link}\n"
            f"• Oleh: {decider_esc}"
        )
    try:
        await context.bot.send_message(chat_id=SDM_GROUP_ID, text=text, parse_mode="HTML")
    except Exception as e:
        log.warning("Gagal mengirim notif keputusan charyarthi ke grup SDM (%s): %s", SDM_GROUP_ID, e)


async def _can_decide_charyarthi(conn, db, user_id: int) -> bool:
    """Cek izin ACC/Tolak pendaftar Chāryārthī: Owner/Admin (.env) atau staf aktif Pengembangan SDM."""
    if is_admin_elevated(user_id):
        return True
    if not conn or not db:
        return False
    u_row = await user_row(conn, db, user_id)
    if not u_row:
        return False
    if u_row["role"] not in (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL):
        return False
    return profile_has_capability(profile_from_row(u_row), "sdm")


async def cmd_acc_charyarthi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    if not await _can_decide_charyarthi(conn, db, update.effective_user.id):
        await update.message.reply_text("Perintah ini hanya untuk Owner, Admin, atau Tim SDM.")
        return
    parts = (update.message.text or "").split()
    if len(parts) < 2:
        await update.message.reply_text("Format: <code>/acc_charyarthi &lt;user_id&gt; [1|2]</code>\nContoh: <code>/acc_charyarthi 123456789 1</code>", parse_mode="HTML")
        return
    try:
        target_uid = int(parts[1])
    except ValueError:
        await update.message.reply_text("ID pengguna harus berupa angka.")
        return
    choice_num = parts[2] if len(parts) > 2 and parts[2] in ("1", "2", "3") else "1"

    row_t = await user_row(conn, db, target_uid)
    if not row_t:
        await update.message.reply_text("Pengguna tidak ditemukan di database.")
        return
    if row_t["role"] != ROLE_CHARYARTHI:
        await update.message.reply_text(f"Pengguna saat ini bukan berstatus Chāryārthī (role: {row_t['role']}).")
        return

    prof_t = profile_from_row(row_t)
    if choice_num == "1":
        accepted_div = prof_t.get("target_division_1")
    elif choice_num == "2":
        accepted_div = prof_t.get("target_division_2") or prof_t.get("target_division_1")
    else:
        accepted_div = prof_t.get("target_division_3") or prof_t.get("target_division_1")
    accepted_lbl = get_division_label(accepted_div)

    cur_jabs = normalize_multi_choice_value(prof_t.get("position_detail"))
    if accepted_div and accepted_div not in cur_jabs:
        cur_jabs.append(accepted_div)

    await db.set_profile_partial(conn, target_uid, {
        "position_detail": cur_jabs,
        "application_status": "ACCEPTED",
        "accepted_division": accepted_div,
    })
    await db.set_role(conn, target_uid, ROLE_INTERNAL)

    name_disp = prof_t.get("full_name") or row_t["first_name"] or str(target_uid)
    await update.message.reply_text(
        f"✅ Berhasil menerima <a href=\"tg://user?id={target_uid}\">{html.escape(name_disp)}</a> "
        f"sebagai Charya di divisi <b>{accepted_lbl}</b>.",
        parse_mode="HTML"
    )

    try:
        msg_dm = (
            "🎉 <b>Selamat! Anda Dinyatakan LULUS Seleksi Charya!</b>\n\n"
            f"Anda resmi diterima sebagai staf Institut Dhruva Ekāgra pada divisi <b>{accepted_lbl}</b>.\n\n"
            "<b>Langkah Selanjutnya</b>, silakan masuk ke grup staf dengan tautan berikut:\n"
            "https://t.me/+Q7JFQS6ZV5s5N2Vl"
        )
        await context.bot.send_message(chat_id=target_uid, text=msg_dm, parse_mode="HTML")
    except Exception as e:
        log.warning("Gagal mengirim DM notifikasi penerimaan ke %s: %s", target_uid, e)


async def cmd_reject_charyarthi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    if not await _can_decide_charyarthi(conn, db, update.effective_user.id):
        await update.message.reply_text("Perintah ini hanya untuk Owner, Admin, atau Tim SDM.")
        return
    parts = (update.message.text or "").split()
    if len(parts) < 2:
        await update.message.reply_text("Format: <code>/reject_charyarthi &lt;user_id&gt;</code>\nContoh: <code>/reject_charyarthi 123456789</code>", parse_mode="HTML")
        return
    try:
        target_uid = int(parts[1])
    except ValueError:
        await update.message.reply_text("ID pengguna harus berupa angka.")
        return

    row_t = await user_row(conn, db, target_uid)
    if not row_t:
        await update.message.reply_text("Pengguna tidak ditemukan di database.")
        return
    if row_t["role"] != ROLE_CHARYARTHI:
        await update.message.reply_text(f"Pengguna saat ini bukan berstatus Chāryārthī (role: {row_t['role']}).")
        return

    prof_t = profile_from_row(row_t)
    name = prof_t.get("full_name") or row_t["first_name"] or "Pengguna"

    await db.set_role(conn, target_uid, ROLE_PUBLIC)
    await db.set_profile_partial(conn, target_uid, {
        "application_status": "REJECTED",
        "target_division_1": None,
        "target_division_2": None,
        "target_division_3": None,
        "charyarthi_reason": None,
    })
    await db.clear_charyarthi_user_answers(conn, target_uid)

    await update.message.reply_text(
        f"❌ Lamaran <a href=\"tg://user?id={target_uid}\">{html.escape(name)}</a> telah ditolak dan role di-rollback ke publik.",
        parse_mode="HTML"
    )

    try:
        msg_dm = (
            f"Halo <b>{html.escape(name)}</b>,\n\n"
            "Terima kasih banyak atas antusiasme dan partisipasi Anda dalam Penerimaan Staf Charya.\n\n"
            "Setelah melalui proses peninjauan berkas, kami menginformasikan bahwa saat ini Anda belum berhasil lolos untuk divisi yang dipilih. Namun, apabila masih berminat untuk bergabung, Anda dipersilakan mendaftar kembali dengan memilih divisi lain.\n\n"
            "Terima kasih atas pengertiannya dan semoga tetap bersemangat! 🙏"
        )
        await context.bot.send_message(chat_id=target_uid, text=msg_dm, parse_mode="HTML")
    except Exception as e:
        log.warning("Gagal mengirim DM penolakan ke %s: %s", target_uid, e)


async def build_charyarthi_settings_keyboard(db, conn) -> InlineKeyboardMarkup:
    is_open = await is_charyarthi_oprec_open(db, conn)
    master_icon = "✅ DIBUKA" if is_open else "❌ DITUTUP"
    master_cb = f"setcharyarthi:master:{'0' if is_open else '1'}"

    keyboard = [
        [InlineKeyboardButton(f"🔘 Status Rekrutmen: {master_icon}", callback_data=master_cb)]
    ]

    all_divs = get_charyarthi_divisions()
    for div_id, div_lbl in all_divs:
        div_val = await db.get_setting(conn, f"charyarthi_div_{div_id}", "1")
        is_active = div_val == "1"
        icon = "✅" if is_active else "❌"
        cb = f"setcharyarthi:div:{div_id}:{'0' if is_active else '1'}"
        keyboard.append([InlineKeyboardButton(f"{icon} {div_lbl}", callback_data=cb)])

    keyboard.append([
        InlineKeyboardButton("🟢 Buka Semua", callback_data="setcharyarthi:bulk:1"),
        InlineKeyboardButton("🔴 Tutup Semua", callback_data="setcharyarthi:bulk:0"),
    ])
    keyboard.append([InlineKeyboardButton("💾 Simpan & Tutup", callback_data="setcharyarthi:close:0")])
    return InlineKeyboardMarkup(keyboard)


async def cmd_setting_charyarthi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    is_auth = is_admin_elevated(update.effective_user.id) or (PETINGGI_GID and update.effective_chat.id == PETINGGI_GID)
    if not is_auth:
        await update.message.reply_text("Perintah ini hanya untuk admin atau owner.")
        return

    conn = _conn(context)
    db = _db(context)
    reply_markup = await build_charyarthi_settings_keyboard(db, conn)
    text = (
        "⚙️ <b>Pengaturan Open Recruitment Chāryārthī</b>\n\n"
        "Klik tombol di bawah untuk membuka (✅) atau menutup (❌) pendaftaran secara keseluruhan "
        "maupun per divisi tertentu.\n\n"
        "<i>Hanya divisi bertanda ✅ yang akan muncul pada menu pendaftaran pelamar.</i>"
    )
    await update.message.reply_text(text, reply_markup=reply_markup, parse_mode="HTML")


async def _can_manage_soal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    chat_id = update.effective_chat.id if update.effective_chat else 0
    uid = update.effective_user.id if update.effective_user else 0
    if is_admin_elevated(uid):
        return True
    if SDM_CH_ID and chat_id == SDM_CH_ID:
        return True
    if SDM_GID and chat_id == SDM_GID:
        return True
    if PETINGGI_GID and chat_id == PETINGGI_GID:
        return True
    conn = _conn(context)
    db = _db(context)
    u_row = await user_row(conn, db, uid)
    if u_row:
        prof = profile_from_row(u_row)
        if profile_has_capability(prof, "sdm") or u_row["role"] in (ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL):
            return True
    return False


def _format_valid_divisions_text() -> str:
    all_divs = get_charyarthi_divisions()
    lines = []
    for did, dlbl in all_divs:
        clean_alias = did[2:] if did.startswith("d_") else did
        lines.append(f"• <b>{html.escape(dlbl)}:</b> <code>{clean_alias}</code> <i>(atau <code>{did}</code>)</i>")
    return "\n".join(lines)


async def _render_admin_soal_menu(conn, db) -> tuple[str, InlineKeyboardMarkup]:
    all_divs = get_charyarthi_divisions()
    buttons = []
    row = []
    for div_id, div_lbl in all_divs:
        row.append(InlineKeyboardButton(div_lbl, callback_data=f"soal:adm_div:{div_id}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton("❌ Tutup Menu", callback_data="soal:adm_close")])

    div_list_text = _format_valid_divisions_text()

    text = (
        "⚙️ <b>PENGATURAN SOAL TES CHĀRYĀRTHĪ</b>\n"
        "━━━━━━━━━━━━━━━━━━━\n"
        "Silakan klik tombol divisi di bawah, atau gunakan ID variabel berikut untuk perintah teks cepat:\n\n"
        f"📌 <b>Daftar ID Variabel Divisi:</b>\n{div_list_text}\n\n"
        "💡 <b>Panduan Perintah Cepat:</b>\n"
        "• <code>/soal &lt;id_divisi&gt;</code> — lihat daftar soal divisi\n"
        "• <code>/setsoal &lt;id_divisi&gt;</code> — input banyak soal sekaligus (bulk paste)\n"
        "• <code>/tambah_soal &lt;id_divisi&gt; &lt;teks&gt;</code> — tambah 1 soal susulan\n"
        "• <code>/hapus_soal &lt;id_divisi&gt; &lt;no&gt;</code> — hapus soal nomor tertentu"
    )
    return text, InlineKeyboardMarkup(buttons)


async def _render_admin_division_soal(div_id: str, conn, db) -> tuple[str, InlineKeyboardMarkup]:
    questions = await db.get_charyarthi_questions(conn, div_id)
    div_lbl = get_division_label(div_id)
    clean_alias = div_id[2:] if div_id.startswith("d_") else div_id
    text = (
        f"📋 <b>Daftar Soal Tes: {html.escape(div_lbl)}</b>\n"
        f"🔑 <b>ID Variabel:</b> <code>{clean_alias}</code> <i>(atau <code>{div_id}</code>)</i>\n"
        f"📊 <b>Total Soal:</b> {len(questions)} Pertanyaan\n"
        "━━━━━━━━━━━━━━━━━━━\n"
    )
    if not questions:
        text += "<i>(Belum ada soal khusus untuk divisi ini. Pelamar tidak akan ditanya tes esai tambahan.)</i>\n"
    else:
        for q in questions:
            q_txt = q["question_text"]
            if len(q_txt) > 140:
                q_txt = q_txt[:140] + "..."
            text += f"<b>{q['question_order']}.</b> {html.escape(q_txt)}\n"
            if len(text) > 3400:
                rem = len(questions) - q["question_order"]
                if rem > 0:
                    text += f"<i>... dan {rem} soal lainnya</i>\n"
                break
    text += "━━━━━━━━━━━━━━━━━━━\n<i>Pilih tindakan di bawah ini:</i>"

    buttons = [
        [InlineKeyboardButton("➕ Tambah 1 Soal", callback_data=f"soal:adm_add:{div_id}")],
    ]
    if questions:
        buttons.append([InlineKeyboardButton("🗑️ Hapus Soal Tertentu", callback_data=f"soal:adm_del_menu:{div_id}")])
        buttons.append([InlineKeyboardButton("⚠️ Kosongkan Semua Soal", callback_data=f"soal:adm_reset:{div_id}")])
    buttons.append([InlineKeyboardButton("🔙 Pilih Divisi Lain", callback_data="soal:adm_menu")])
    buttons.append([InlineKeyboardButton("❌ Tutup", callback_data="soal:adm_close")])
    return text, InlineKeyboardMarkup(buttons)


async def cmd_soal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _can_manage_soal(update, context):
        await update.effective_message.reply_text("⛔ Perintah ini hanya dapat diakses oleh Tim SDM, Petinggi, dan Staf Internal.")
        return
    conn = _conn(context)
    db = _db(context)
    args = context.args or []
    if args:
        query = " ".join(args).strip()
        div_id = resolve_division_id(query)
        if not div_id:
            all_divs = get_charyarthi_divisions()
            valid_ids = ", ".join(f"<code>{did[2:] if did.startswith('d_') else did}</code>" for did, _ in all_divs)
            await update.effective_message.reply_text(
                f"❌ Divisi '<code>{html.escape(query)}</code>' tidak ditemukan.\n\n"
                f"📌 <b>ID yang tersedia:</b> {valid_ids}\nContoh: <code>/soal editor</code>",
                parse_mode="HTML"
            )
            return
        text_res, kb = await _render_admin_division_soal(div_id, conn, db)
        await update.effective_message.reply_text(text_res, reply_markup=kb, parse_mode="HTML")
        return

    text_res, kb = await _render_admin_soal_menu(conn, db)
    await update.effective_message.reply_text(text_res, reply_markup=kb, parse_mode="HTML")


async def cmd_setsoal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _can_manage_soal(update, context):
        await update.effective_message.reply_text("⛔ Perintah ini hanya dapat diakses oleh Tim SDM, Petinggi, dan Staf Internal.")
        return
    raw_text = update.effective_message.text or ""
    lines = raw_text.strip().split("\n")
    first_line = lines[0].strip()
    parts = first_line.split(maxsplit=1)
    all_divs = get_charyarthi_divisions()
    valid_ids = ", ".join(f"<code>{did[2:] if did.startswith('d_') else did}</code>" for did, _ in all_divs)

    if len(parts) < 2:
        help_msg = (
            "⚠️ <b>Format Input Soal Sekaligus (Bulk Paste):</b>\n\n"
            "<code>/setsoal &lt;id_divisi&gt;\n"
            "1. Teks pertanyaan pertama\n"
            "2. Teks pertanyaan kedua\n"
            "3. Teks pertanyaan ketiga</code>\n\n"
            f"📌 <b>ID Divisi yang Tersedia:</b>\n{valid_ids}\n\n"
            "<i>Contoh:</i>\n"
            "<code>/setsoal editor\n"
            "1. Ceritakan portofolio dan pengalaman kepenulisan Anda.\n"
            "2. Tools apa saja yang Anda kuasai untuk editing?\n"
            "3. Bagaimana cara Anda mengatasi revisi di saat deadline?</code>"
        )
        await update.effective_message.reply_text(help_msg, parse_mode="HTML")
        return

    div_arg = parts[1].strip()
    div_id = resolve_division_id(div_arg)
    if not div_id:
        await update.effective_message.reply_text(
            f"❌ Divisi '<code>{html.escape(div_arg)}</code>' tidak ditemukan.\n\n"
            f"📌 <b>ID yang tersedia:</b> {valid_ids}",
            parse_mode="HTML"
        )
        return

    import re
    questions = []
    for line in lines[1:]:
        stripped = line.strip()
        if not stripped:
            continue
        m = re.match(r"^\s*\d+[\.\)]\s*(.+)$", stripped)
        if m:
            questions.append(m.group(1).strip())
        else:
            questions.append(stripped)

    if not questions:
        await update.effective_message.reply_text("❌ Tidak ada teks pertanyaan yang ditemukan di bawah baris perintah.", parse_mode="HTML")
        return

    conn = _conn(context)
    db = _db(context)
    await db.set_charyarthi_questions_bulk(conn, div_id, questions)
    div_lbl = get_division_label(div_id)

    resp = (
        f"✅ <b>Berhasil Menyimpan {len(questions)} Soal Tes untuk Divisi {html.escape(div_lbl)}!</b>\n"
        "━━━━━━━━━━━━━━━━━━━\n"
    )
    for idx, q_txt in enumerate(questions, start=1):
        resp += f"<b>{idx}.</b> {html.escape(q_txt)}\n"
    resp += "\n<i>Pelamar divisi ini akan otomatis mendapatkan pertanyaan di atas.</i>"
    await update.effective_message.reply_text(resp, parse_mode="HTML")


async def cmd_tambah_soal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _can_manage_soal(update, context):
        await update.effective_message.reply_text("⛔ Perintah ini hanya dapat diakses oleh Tim SDM, Petinggi, dan Staf Internal.")
        return
    args = context.args or []
    all_divs = get_charyarthi_divisions()
    valid_ids = ", ".join(f"<code>{did[2:] if did.startswith('d_') else did}</code>" for did, _ in all_divs)

    if len(args) < 2:
        await update.effective_message.reply_text(
            "⚠️ <b>Format:</b> <code>/tambah_soal &lt;id_divisi&gt; &lt;teks pertanyaan&gt;</code>\n\n"
            f"📌 <b>ID Divisi yang Tersedia:</b>\n{valid_ids}\n\n"
            "<b>Contoh:</b>\n"
            "• <code>/tambah_soal editor Apa motivasimu melamar di divisi ini?</code>\n"
            "• <code>/tambah_soal hrd Ceritakan pengalamanmu mengelola tim.</code>",
            parse_mode="HTML"
        )
        return
    div_arg = args[0]
    div_id = resolve_division_id(div_arg)
    if not div_id:
        await update.effective_message.reply_text(
            f"❌ Divisi '<code>{html.escape(div_arg)}</code>' tidak ditemukan.\n\n"
            f"📌 <b>Pilihan ID yang valid:</b> {valid_ids}",
            parse_mode="HTML"
        )
        return
    q_text = " ".join(args[1:]).strip()
    conn = _conn(context)
    db = _db(context)
    await db.add_charyarthi_question(conn, div_id, q_text)
    div_lbl = get_division_label(div_id)
    clean_alias = div_id[2:] if div_id.startswith("d_") else div_id
    await update.effective_message.reply_text(
        f"✅ Berhasil menambahkan soal baru untuk divisi <b>{html.escape(div_lbl)}</b>!\n\n"
        f"Ketik <code>/soal {clean_alias}</code> untuk memeriksa.",
        parse_mode="HTML"
    )


async def cmd_hapus_soal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _can_manage_soal(update, context):
        await update.effective_message.reply_text("⛔ Perintah ini hanya dapat diakses oleh Tim SDM, Petinggi, dan Staf Internal.")
        return
    args = context.args or []
    all_divs = get_charyarthi_divisions()
    valid_ids = ", ".join(f"<code>{did[2:] if did.startswith('d_') else did}</code>" for did, _ in all_divs)

    if len(args) < 2:
        await update.effective_message.reply_text(
            "⚠️ <b>Format:</b> <code>/hapus_soal &lt;id_divisi&gt; &lt;nomor soal&gt;</code>\n\n"
            f"📌 <b>ID Divisi yang Tersedia:</b>\n{valid_ids}\n\n"
            "Contoh: <code>/hapus_soal editor 2</code>",
            parse_mode="HTML"
        )
        return
    div_arg = args[0]
    div_id = resolve_division_id(div_arg)
    if not div_id:
        await update.effective_message.reply_text(
            f"❌ Divisi '<code>{html.escape(div_arg)}</code>' tidak ditemukan.\n\n"
            f"📌 <b>Pilihan ID yang valid:</b> {valid_ids}",
            parse_mode="HTML"
        )
        return
    try:
        order_num = int(args[1])
    except ValueError:
        await update.effective_message.reply_text("❌ Nomor soal harus berupa angka.")
        return
    conn = _conn(context)
    db = _db(context)
    questions = await db.get_charyarthi_questions(conn, div_id)
    target_q = next((q for q in questions if q["question_order"] == order_num), None)
    if not target_q:
        await update.effective_message.reply_text(f"❌ Soal nomor {order_num} tidak ditemukan untuk divisi ini.")
        return
    await db.delete_charyarthi_question(conn, target_q["id"])
    div_lbl = get_division_label(div_id)
    await update.effective_message.reply_text(f"✅ Soal nomor {order_num} untuk divisi <b>{html.escape(div_lbl)}</b> berhasil dihapus!", parse_mode="HTML")


async def cmd_reset_soal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _can_manage_soal(update, context):
        await update.effective_message.reply_text("⛔ Perintah ini hanya dapat diakses oleh Tim SDM, Petinggi, dan Staf Internal.")
        return
    args = context.args or []
    all_divs = get_charyarthi_divisions()
    valid_ids = ", ".join(f"<code>{did[2:] if did.startswith('d_') else did}</code>" for did, _ in all_divs)

    if not args:
        await update.effective_message.reply_text(
            "⚠️ <b>Format:</b> <code>/reset_soal &lt;id_divisi&gt;</code>\n\n"
            f"📌 <b>ID Divisi yang Tersedia:</b>\n{valid_ids}",
            parse_mode="HTML"
        )
        return
    div_arg = args[0]
    div_id = resolve_division_id(div_arg)
    if not div_id:
        await update.effective_message.reply_text(
            f"❌ Divisi '<code>{html.escape(div_arg)}</code>' tidak ditemukan.\n\n"
            f"📌 <b>Pilihan ID yang valid:</b> {valid_ids}",
            parse_mode="HTML"
        )
        return
    conn = _conn(context)
    db = _db(context)
    await db.clear_charyarthi_questions(conn, div_id)
    div_lbl = get_division_label(div_id)
    await update.effective_message.reply_text(f"🗑️ Seluruh soal untuk divisi <b>{html.escape(div_lbl)}</b> telah dikosongkan.", parse_mode="HTML")


async def cmd_chat(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    uid = update.effective_user.id
    if not is_owner(uid):
        await update.message.reply_text("⛔ Perintah ini khusus Owner.")
        return

    raw_text = (update.message.text or update.message.caption or "").strip()
    parts = raw_text.split(maxsplit=2)
    if len(parts) < 2:
        await update.message.reply_text(
            "⚠️ <b>Format Penggunaan:</b>\n"
            "<code>/chat &lt;@username|ID&gt; &lt;pesan&gt;</code>\n\n"
            "<b>Contoh:</b>\n"
            "• <code>/chat @username Halo apa kabar</code>\n"
            "• <code>/chat 123456789 Halo</code>\n"
            "• Kirim Foto/Media dengan caption: <code>/chat @username [pesan]</code>\n"
            "• Reply pesan/media apa pun dengan: <code>/chat @username [pesan]</code>",
            parse_mode="HTML",
        )
        return

    target_query = parts[1].strip()
    extra_text = parts[2].strip() if len(parts) >= 3 else ""

    reply_msg = update.message.reply_to_message
    has_direct_media = bool(
        update.message.photo
        or update.message.video
        or update.message.document
        or update.message.audio
        or update.message.voice
        or update.message.animation
        or update.message.sticker
        or update.message.video_note
    )
    has_reply_content = bool(
        reply_msg
        and (
            reply_msg.text
            or reply_msg.photo
            or reply_msg.video
            or reply_msg.document
            or reply_msg.audio
            or reply_msg.voice
            or reply_msg.animation
            or reply_msg.sticker
            or reply_msg.video_note
        )
    )

    if not extra_text and not has_direct_media and not has_reply_content:
        await update.message.reply_text("⚠️ Isi pesan tidak boleh kosong. Sertakan teks atau lampirkan media.")
        return

    conn = _conn(context)
    db = _db(context)

    target_id, target_desc = await resolve_target_user(conn, db, target_query)
    if not target_id:
        await update.message.reply_text(
            f"❌ Target <code>{html.escape(target_query)}</code> tidak ditemukan di database maupun Telegram.",
            parse_mode="HTML",
        )
        return

    try:
        await send_message_or_media_to_target(
            bot=context.bot,
            target_id=target_id,
            message=update.message,
            text_or_caption=extra_text,
            source_message=reply_msg,
        )
        await update.message.reply_text(
            f"✅ Pesan berhasil dikirim ke <b>{html.escape(target_desc)}</b>.",
            parse_mode="HTML",
        )
    except Forbidden:
        await update.message.reply_text(
            f"❌ Gagal: Bot diblokir oleh user <b>{html.escape(target_desc)}</b>.",
            parse_mode="HTML",
        )
    except BadRequest as e:
        err_msg = str(e).lower()
        if "chat not found" in err_msg or "bot can't initiate conversation" in err_msg:
            await update.message.reply_text(
                f"❌ Gagal: User <b>{html.escape(target_desc)}</b> belum pernah memulai (<code>/start</code>) chat dengan bot ini.",
                parse_mode="HTML",
            )
        else:
            await update.message.reply_text(
                f"❌ Gagal mengirim ke <b>{html.escape(target_desc)}</b>: {html.escape(str(e))}",
                parse_mode="HTML",
            )
    except Exception as e:
        await update.message.reply_text(
            f"❌ Gagal mengirim pesan: {html.escape(str(e))}",
            parse_mode="HTML",
        )


_BOT_GROUPS_PAGE_SIZE = 8
_BOT_GROUPS_FILTER_BD_KEY = "botgrp_filters"
_MAX_BOT_GROUPS_FILTERS = 200


def _fold_group_query(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()


def _set_bot_groups_filter(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int, name_filter: str
) -> None:
    app = getattr(context, "application", None)
    bot_data = getattr(app, "bot_data", None)
    if not isinstance(bot_data, dict):
        return
    store = bot_data.setdefault(_BOT_GROUPS_FILTER_BD_KEY, OrderedDict())
    if not isinstance(store, OrderedDict):
        store = OrderedDict(store)
        bot_data[_BOT_GROUPS_FILTER_BD_KEY] = store
    key = (int(chat_id), int(message_id))
    clean = (name_filter or "").strip()
    if clean:
        store[key] = clean
        store.move_to_end(key)
        while len(store) > _MAX_BOT_GROUPS_FILTERS:
            store.popitem(last=False)
    else:
        store.pop(key, None)


def _get_bot_groups_filter(
    context: ContextTypes.DEFAULT_TYPE, chat_id: int, message_id: int
) -> str:
    app = getattr(context, "application", None)
    bot_data = getattr(app, "bot_data", None)
    if not isinstance(bot_data, dict):
        return ""
    store = bot_data.get(_BOT_GROUPS_FILTER_BD_KEY)
    if isinstance(store, dict):
        return str(store.get((int(chat_id), int(message_id)), "") or "")
    return ""


def _extract_group_filter_from_update(
    update: Update, context: ContextTypes.DEFAULT_TYPE
) -> str:
    args = getattr(context, "args", None) or []
    if args:
        return " ".join(str(a) for a in args).strip()
    raw = (getattr(update.message, "text", None) or "").strip()
    parts = raw.split(maxsplit=1)
    return parts[1].strip() if len(parts) > 1 else ""


def _is_chat_gone_error(exc: Exception) -> bool:
    if isinstance(exc, Forbidden):
        return True
    msg = str(exc).lower()
    return any(
        tok in msg
        for tok in (
            "chat not found",
            "chat is deactivated",
            "chat was deactivated",
            "group chat was deactivated",
            "bot was kicked",
            "bot is not a member",
            "not a member of the",
        )
    )


async def _fetch_group_info_and_link(
    bot, db, conn, chat_id: int, cached_title: str
) -> dict:
    fallback_title = cached_title or "Tanpa Nama"
    inferred_type = "group" if str(chat_id).startswith("-") and not str(chat_id).startswith("-100") else "supergroup"
    try:
        chat = await bot.get_chat(chat_id)
    except Exception as e:
        if _is_chat_gone_error(e):
            try:
                await db.upsert_bot_chat(
                    conn=conn,
                    chat_id=chat_id,
                    chat_type=inferred_type,
                    title=fallback_title,
                    is_active=False,
                )
            except Exception:
                pass
            return {
                "chat_id": chat_id,
                "title": fallback_title,
                "link": None,
                "link_note": "Bot sudah keluar / tidak ditemukan (dinonaktifkan dari daftar)",
                "still_active": False,
            }
        return {
            "chat_id": chat_id,
            "title": fallback_title,
            "link": None,
            "link_note": "Gagal mengambil info/link grup",
            "still_active": True,
        }

    title = getattr(chat, "title", None) or fallback_title
    chat_type = getattr(chat, "type", None) or inferred_type
    migrated_to = getattr(chat, "migrate_to_chat_id", None)
    if isinstance(migrated_to, int) and not isinstance(migrated_to, bool) and migrated_to < 0:
        try:
            await db.upsert_bot_chat(
                conn=conn,
                chat_id=chat_id,
                chat_type=chat_type,
                title=title,
                is_active=False,
            )
        except Exception:
            pass
        return {
            "chat_id": chat_id,
            "title": title,
            "link": None,
            "link_note": f"Grup migrasi ke supergroup ({migrated_to}); ID lama dinonaktifkan",
            "still_active": False,
        }

    if chat_type in ("group", "supergroup") and getattr(chat, "title", None) and chat.title != cached_title:
        try:
            await db.upsert_bot_chat(
                conn=conn,
                chat_id=chat_id,
                chat_type=chat_type,
                title=title,
                is_active=True,
            )
        except Exception:
            pass

    username = getattr(chat, "username", None)
    invite_link = getattr(chat, "invite_link", None)
    if username:
        link = f"https://t.me/{username}"
        link_note = "Publik"
    elif invite_link:
        link = invite_link
        link_note = "Invite"
    else:
        link = None
        try:
            exported = await bot.export_chat_invite_link(chat_id)
            if exported:
                link = exported
                link_note = "Invite"
            else:
                link_note = "Privat (link tidak tersedia)"
        except Exception:
            link_note = "Privat (bot bukan admin / tanpa izin invite)"

    return {
        "chat_id": chat_id,
        "title": title,
        "link": link,
        "link_note": link_note,
        "still_active": True,
    }


async def _build_bot_groups_view(
    bot, db, conn, page: int = 0, name_filter: str = ""
) -> tuple[str, InlineKeyboardMarkup | None]:
    chats = await db.list_active_bot_chats(conn, chat_type="group")
    chats = sorted(chats, key=lambda item: ((item[1] or "").lower(), item[0]))
    clean_filter = (name_filter or "").strip()
    if clean_filter:
        tokens = [t for t in _fold_group_query(clean_filter).split() if t]
        if tokens:
            chats = [
                (cid, t)
                for cid, t in chats
                if all(tok in _fold_group_query(t or "") for tok in tokens)
            ]

    if not chats:
        if clean_filter:
            return (
                f"📋 <b>Daftar Grup Bot Aktif</b> — Filter: <code>{html.escape(clean_filter)}</code>\n\n"
                "ℹ️ Tidak ditemukan grup aktif yang cocok dengan nama tersebut.",
                InlineKeyboardMarkup(
                    [[InlineKeyboardButton("📋 Tampilkan Semua Grup", callback_data="botgrp:all")]]
                ),
            )
        return (
            "📋 <b>Daftar Grup Bot Aktif</b>\n\n"
            "ℹ️ Bot saat ini belum terdaftar bergabung di grup mana pun.",
            None,
        )

    total = len(chats)
    total_pages = max(1, (total + _BOT_GROUPS_PAGE_SIZE - 1) // _BOT_GROUPS_PAGE_SIZE)
    page = max(0, min(page, total_pages - 1))
    start = page * _BOT_GROUPS_PAGE_SIZE
    page_items = chats[start : start + _BOT_GROUPS_PAGE_SIZE]

    infos = await asyncio.gather(
        *[_fetch_group_info_and_link(bot, db, conn, cid, title) for cid, title in page_items]
    )

    if clean_filter:
        header = (
            f"📋 <b>Daftar Grup Bot Aktif</b> — Filter: <code>{html.escape(clean_filter)}</code> "
            f"(Cocok: {total} | Hal {page + 1}/{total_pages})\n"
        )
    else:
        header = f"📋 <b>Daftar Grup Bot Aktif</b> (Total: {total} | Hal {page + 1}/{total_pages})\n"
    lines = [header]
    kb_rows: list[list[InlineKeyboardButton]] = []

    for offset, info in enumerate(infos):
        num = start + offset + 1
        title = info["title"]
        cid = info["chat_id"]
        lines.append(f"{num}. <b>{html.escape(title)}</b>")
        lines.append(f"   • ID: <code>{cid}</code>")
        if info["link"]:
            safe_link = html.escape(info["link"], quote=True)
            lines.append(
                f'   • Link: <a href="{safe_link}">{html.escape(info["link"])}</a> ({html.escape(info["link_note"])})'
            )
        else:
            lines.append(f'   • Link: <i>{html.escape(info["link_note"])}</i>')
        lines.append("")

        if info["still_active"]:
            short_name = title if len(title) <= 26 else f"{title[:25]}…"
            kb_rows.append(
                [
                    InlineKeyboardButton(
                        f"🚪 Keluarkan: {short_name}",
                        callback_data=f"botgrp:ask:{cid}:{page}",
                    )
                ]
            )

    lines.append(
        "<i>Gunakan tombol di bawah untuk mengeluarkan bot dari grup tertentu, atau ketik:</i>\n"
        "<code>/kickbot &lt;chat_id&gt;</code>"
    )

    if total_pages > 1:
        nav_row: list[InlineKeyboardButton] = []
        if page > 0:
            nav_row.append(InlineKeyboardButton("⬅️ Prev", callback_data=f"botgrp:page:{page - 1}"))
        nav_row.append(InlineKeyboardButton(f"{page + 1}/{total_pages}", callback_data="botgrp:noop"))
        if page < total_pages - 1:
            nav_row.append(InlineKeyboardButton("Next ➡️", callback_data=f"botgrp:page:{page + 1}"))
        kb_rows.append(nav_row)

    footer_row = [InlineKeyboardButton("🔄 Refresh", callback_data=f"botgrp:page:{page}")]
    if clean_filter:
        footer_row.append(InlineKeyboardButton("📋 Semua Grup", callback_data="botgrp:all"))
    kb_rows.append(footer_row)
    return "\n".join(lines), InlineKeyboardMarkup(kb_rows)


async def _kick_bot_from_group(
    bot, db, conn, chat_id: int
) -> tuple[bool, str]:
    chat_data = await db.get_bot_chat(conn, chat_id)
    if chat_data and chat_data["type"] not in ("group", "supergroup"):
        return False, "❌ Target ID tersebut bukan grup atau supergroup."

    title = (chat_data["title"] if chat_data and chat_data["title"] else None) or str(chat_id)
    chat_type = (chat_data["type"] if chat_data and chat_data["type"] else None) or "supergroup"

    try:
        await bot.leave_chat(chat_id)
        await db.upsert_bot_chat(
            conn=conn,
            chat_id=chat_id,
            chat_type=chat_type,
            title=title,
            is_active=False,
        )
        return (
            True,
            f"✅ Bot berhasil keluar dari grup <b>{html.escape(title)}</b> (<code>{chat_id}</code>).",
        )
    except Exception as e:
        if _is_chat_gone_error(e):
            await db.upsert_bot_chat(
                conn=conn,
                chat_id=chat_id,
                chat_type=chat_type,
                title=title,
                is_active=False,
            )
            return (
                True,
                f"ℹ️ Bot sudah tidak berada di grup <b>{html.escape(title)}</b> (<code>{chat_id}</code>). Status diperbarui menjadi nonaktif.",
            )
        return (
            False,
            f"❌ Gagal mengeluarkan bot dari grup <b>{html.escape(title)}</b> (<code>{chat_id}</code>): {html.escape(str(e))}",
        )


async def cmd_bot_groups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only: menampilkan daftar grup tempat bot bergabung (+ filter nama opsional) beserta link & tombol keluar."""
    if not update.effective_user or not update.message:
        return
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("⛔ Perintah ini khusus Owner.")
        return

    conn = _conn(context)
    db = _db(context)
    name_filter = _extract_group_filter_from_update(update, context)
    text, markup = await _build_bot_groups_view(
        context.bot, db, conn, page=0, name_filter=name_filter
    )
    sent_msg = await update.message.reply_text(
        text,
        parse_mode="HTML",
        disable_web_page_preview=True,
        reply_markup=markup,
    )
    if name_filter and sent_msg is not None:
        s_cid = getattr(sent_msg, "chat_id", None) or getattr(getattr(sent_msg, "chat", None), "id", None)
        s_mid = getattr(sent_msg, "message_id", None)
        if isinstance(s_cid, int) and isinstance(s_mid, int):
            _set_bot_groups_filter(context, s_cid, s_mid, name_filter)


async def cmd_kick_bot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only: mengeluarkan bot dari grup tertentu berdasarkan chat_id."""
    if not update.effective_user or not update.message:
        return
    if not is_owner(update.effective_user.id):
        await update.message.reply_text("⛔ Perintah ini khusus Owner.")
        return

    args = getattr(context, "args", None) or []
    if not args:
        await update.message.reply_text(
            "Gunakan: <code>/kickbot &lt;chat_id&gt;</code>\n"
            "Cek daftar ID grup aktif melalui <code>/grup</code>.",
            parse_mode="HTML",
        )
        return

    raw_id = args[0].strip()
    try:
        target_chat_id = int(raw_id)
    except ValueError:
        await update.message.reply_text(
            "❌ Format <code>chat_id</code> tidak valid. Harus berupa angka negatif grup (contoh: <code>-1001234567890</code>).",
            parse_mode="HTML",
        )
        return

    if target_chat_id >= 0:
        await update.message.reply_text(
            "❌ ID grup harus berupa angka negatif (contoh: <code>-1001234567890</code>). Cek daftar ID via <code>/grup</code>.",
            parse_mode="HTML",
        )
        return

    conn = _conn(context)
    db = _db(context)
    _, result_text = await _kick_bot_from_group(context.bot, db, conn, target_chat_id)
    await update.message.reply_text(result_text, parse_mode="HTML")


async def cb_bot_groups(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owner-only callback handler untuk navigasi & kick bot dari grup tertentu."""
    query = update.callback_query
    if not query or not query.from_user:
        return
    if not is_owner(query.from_user.id):
        await query.answer("⛔ Khusus Owner.", show_alert=True)
        return

    data = query.data or ""
    parts = data.split(":")
    action = parts[1] if len(parts) > 1 else ""

    if action == "noop":
        await query.answer()
        return

    conn = _conn(context)
    db = _db(context)
    q_msg = getattr(query, "message", None)
    q_cid = getattr(q_msg, "chat_id", None) or getattr(getattr(q_msg, "chat", None), "id", None)
    q_mid = getattr(q_msg, "message_id", None)
    has_msg_ref = isinstance(q_cid, int) and isinstance(q_mid, int)

    if action == "all":
        await query.answer()
        if has_msg_ref:
            _set_bot_groups_filter(context, q_cid, q_mid, "")
        text, markup = await _build_bot_groups_view(context.bot, db, conn, page=0, name_filter="")
        try:
            await query.edit_message_text(
                text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=markup,
            )
        except BadRequest as e:
            if "message is not modified" not in str(e).lower():
                raise
        return

    if action == "page":
        await query.answer()
        try:
            page = int(parts[2]) if len(parts) > 2 else 0
        except ValueError:
            page = 0
        name_filter = _get_bot_groups_filter(context, q_cid, q_mid) if has_msg_ref else ""
        text, markup = await _build_bot_groups_view(
            context.bot, db, conn, page=page, name_filter=name_filter
        )
        try:
            await query.edit_message_text(
                text,
                parse_mode="HTML",
                disable_web_page_preview=True,
                reply_markup=markup,
            )
        except BadRequest as e:
            if "message is not modified" not in str(e).lower():
                raise
        return

    if action == "ask" and len(parts) >= 4:
        await query.answer()
        try:
            target_cid = int(parts[2])
            page = int(parts[3])
        except ValueError:
            return
        chat_data = await db.get_bot_chat(conn, target_cid)
        title = (chat_data["title"] if chat_data and chat_data["title"] else None) or str(target_cid)
        markup = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "✅ Ya, Keluarkan Bot",
                        callback_data=f"botgrp:kick:{target_cid}:{page}",
                    ),
                    InlineKeyboardButton("❌ Batal", callback_data=f"botgrp:page:{page}"),
                ]
            ]
        )
        await query.edit_message_text(
            "⚠️ <b>Konfirmasi Keluarkan Bot</b>\n\n"
            "Apakah Anda yakin ingin mengeluarkan bot dari grup ini?\n"
            f"• Nama: <b>{html.escape(title)}</b>\n"
            f"• ID: <code>{target_cid}</code>",
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    if action == "kick" and len(parts) >= 4:
        await query.answer()
        try:
            target_cid = int(parts[2])
            page = int(parts[3])
        except ValueError:
            return
        _, result_text = await _kick_bot_from_group(context.bot, db, conn, target_cid)
        markup = InlineKeyboardMarkup(
            [[InlineKeyboardButton("🔙 Kembali ke Daftar Grup", callback_data=f"botgrp:page:{page}")]]
        )
        await query.edit_message_text(
            result_text,
            parse_mode="HTML",
            reply_markup=markup,
        )
        return

    await query.answer()





