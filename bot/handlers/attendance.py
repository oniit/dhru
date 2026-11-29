from __future__ import annotations

import json
import logging
import html
from datetime import datetime
from typing import TYPE_CHECKING

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import ContextTypes

from bot.database import (
    ROLE_ADMIN,
    ROLE_OWNER,
    ROLE_STUDENT,
    ROLE_INTERNAL,
    ROLE_BEM,
    ROLE_MABA,
)
from bot.settings import (
    CHOICES,
    AGRA_REWARD_CLASS_HADIR,
    AGRA_REWARD_CLASS_IZIN,
    AGRA_REWARD_STAFF_AUTO,
    canonical_choice_id,
    choice_label,
    find_choice_item,
    is_general_class_item,
    is_maba_class_item,
    profile_has_capability,
)
from bot.timefmt import TZ, format_local_time, format_time_only

from .common import (
    can_report,
    is_acharyata_profile,
    lecturer_class_ids,
    normalize_multi_choice_value,
    presence_allowed_class_ids,
    profile_from_row,
    student_enrolled_class_ids,
    user_row,
)

if TYPE_CHECKING:
    pass

log = logging.getLogger(__name__)


def _conn(context: ContextTypes.DEFAULT_TYPE):
    return context.application.bot_data["conn"]


def _db(context: ContextTypes.DEFAULT_TYPE):
    return context.application.bot_data["db"]


def _class_label(class_id: str) -> str:
    if class_id == "staff_auto": return "Presensi Harian Charya"
    if class_id == "maba_auto": return "🔔 Presensi Harian Pravesa"
    if class_id == "staff_manual": return "Presensi Charya"
    if class_id == "bem_manual": return "Presensi Yaksa"
    if class_id == "event_bebas": return "Presensi Umum"
    if find_choice_item("classes", class_id):
        return choice_label("classes", class_id)
    if find_choice_item("clubs", class_id):
        return choice_label("clubs", class_id)
    return class_id


def get_automatic_classes(profile: dict, role: str = "") -> list[str]:
    major = (profile.get("major") or "").strip()
    auto = []
    for item in CHOICES.get("classes", []):
        cid = str(item.get("id") or "").strip()
        if not cid:
            continue
        if is_maba_class_item(item):
            if role == ROLE_MABA:
                auto.append(cid)
            continue
        if is_general_class_item(item):
            if major:
                auto.append(cid)
            continue
        m = str(item.get("majors") or "").strip()
        if major and m == major:
            auto.append(cid)
    return auto


def classes_for_presensi(profile: dict, role: str = "") -> list[str]:
    enrolled = student_enrolled_class_ids(profile, role=role)
    teaching = lecturer_class_ids(profile)
    clubs = normalize_multi_choice_value(profile.get("club_enrolled"))
    return list(dict.fromkeys(enrolled + teaching + clubs))


def can_rekap_hadir_session(row, profile: dict, session_class_id: str) -> bool:
    if can_report(row["role"], profile):
        return True
    allowed = presence_allowed_class_ids(row["role"], profile)
    if allowed is None:
        return True
    return session_class_id in allowed


def _can_act_on_presensi(row, profile: dict) -> bool:
    allowed = presence_allowed_class_ids(row["role"], profile)
    return allowed is None or len(allowed) > 0


def _format_presensi_block(
    sess,
    records: list,
    *,
    closed: bool,
    show_record_times: bool,
) -> str:
    c_lab = _class_label(sess["class_id"])
    
    if sess["class_id"] in ("staff_auto", "maba_auto"):
        from datetime import datetime
        from bot.timefmt import TZ
        dt = datetime.fromtimestamp(float(sess['opened_at']), tz=TZ)
        date_str = dt.strftime("%d %B %Y")
        
        lines = [
            f"📋 <b>{html.escape(c_lab)}</b> — {date_str}",
        ]
        if closed:
            lines.append("<i>Sesi harian telah ditutup.</i>")
        else:
            lines.append("Ketuk tombol <b>Hadir</b> dari pesan Bot (DM) Anda.")
    else:
        lines = [
            f"📋 <b>Presensi</b> <code>#{sess['id']}</code> — {html.escape(c_lab)}",
            f"Dibuka: {format_local_time(sess['opened_at'])}",
        ]
        closed_at = sess["closed_at"]
        if closed_at is not None:
            lines.append(f"Ditutup: {format_local_time(closed_at)}")
        if closed:
            lines.append("<i>Sesi ditutup.</i>")
        else:
            lines.append("Ketuk <b>Hadir</b> atau gunakan perintah /hadir.")
            
    lines.append("")
    hadir_records = [r for r in records if dict(r).get("status", "hadir") == "hadir"]
    izin_records = [r for r in records if dict(r).get("status", "hadir") == "izin"]

    lines.append(f"<b>Hadir ({len(hadir_records)})</b>")
    if not hadir_records:
        lines.append("<i>Belum ada.</i>")
    else:
        current_len = sum(len(l) + 1 for l in lines)
        for i, r in enumerate(hadir_records):
            pj = json.loads(r["profile_json"] or "{}")
            name = pj.get("full_name") or r["first_name"] or str(r["telegram_id"])
            name = html.escape(name)
            time_str = f" — <code>{format_time_only(r['recorded_at'])}</code>" if show_record_times else ""
            line = f"• {name}{time_str}"
            if current_len + len(line) + 1 > 3500:
                truncated_count = len(hadir_records) - i
                lines.append(f"• <i>...dan {truncated_count} lainnya</i>")
                break
            lines.append(line)
            current_len += len(line) + 1

    if sess["class_id"] not in ("staff_auto", "maba_auto"):
        lines.append("")
        lines.append(f"<b>Izin ({len(izin_records)})</b>")
        if not izin_records:
            lines.append("<i>Belum ada.</i>")
        else:
            current_len = sum(len(l) + 1 for l in lines)
            for i, r in enumerate(izin_records):
                pj = json.loads(r["profile_json"] or "{}")
                name = pj.get("full_name") or r["first_name"] or str(r["telegram_id"])
                name = html.escape(name)
                time_str = f" — <code>{format_time_only(r['recorded_at'])}</code>" if show_record_times else ""
                line = f"• {name}{time_str}"
                if current_len + len(line) + 1 > 3800:
                    truncated_count = len(izin_records) - i
                    lines.append(f"• <i>...dan {truncated_count} lainnya</i>")
                    break
                lines.append(line)
                current_len += len(line) + 1
    return "\n".join(lines)


def format_local_date(ts: float | None) -> str:
    """Format tanggal saja (tanpa jam/WIB) untuk output ringkas."""
    if ts is None:
        return "—"
    dt = datetime.fromtimestamp(float(ts), tz=TZ)
    return dt.strftime("%d/%m")


async def refresh_presensi_announcement(
    context: ContextTypes.DEFAULT_TYPE,
    db,
    conn,
    session_id: int,
) -> None:
    sess = await db.get_attendance_session(conn, session_id)
    if not sess or not sess["announce_message_id"] or not sess["chat_id"]:
        return
    _, records = await db.attendance_recap_session(conn, session_id)
    closed = sess["closed_at"] is not None
    text = _format_presensi_block(
        sess, records, closed=closed, show_record_times=False
    )
    kb = None
    if not closed:
        if sess["class_id"] != "staff_auto":
            kb = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "✅ Hadir", callback_data=f"h:{session_id}"[:32]
                        ),
                        InlineKeyboardButton(
                            "⏸️ Izin", callback_data=f"i:{session_id}"[:32]
                        )
                    ]
                ]
            )
    try:
        await context.bot.edit_message_text(
            chat_id=sess["chat_id"],
            message_id=sess["announce_message_id"],
            text=text[:4000],
            parse_mode="HTML",
            reply_markup=kb,
        )
    except Exception as e:
        log.debug("edit presensi message: %s", e)


async def refresh_auto_presensi_announcement(context, db, conn, session_id: int):
    # Wrapper for jobs.py
    await refresh_presensi_announcement(context, db, conn, session_id)


async def refresh_maba_presensi_announcement(context, db, conn, session_id: int):
    sess = await db.get_attendance_session(conn, session_id)
    if not sess:
        return
    _, records = await db.attendance_recap_session(conn, session_id)
    closed = sess["closed_at"] is not None
    
    # 1. Update Global Master Message (if exists)
    if sess["announce_message_id"] and sess["chat_id"]:
        text_global = _format_presensi_block(sess, records, closed=closed, show_record_times=False)
        kb_global = None
        if not closed:
            kb_global = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Hadir", callback_data=f"sh:{session_id}")]])
        try:
            await context.bot.edit_message_text(
                chat_id=sess["chat_id"],
                message_id=sess["announce_message_id"],
                text=text_global[:4000],
                parse_mode="HTML",
                reply_markup=kb_global,
            )
        except Exception as e:
            log.debug("edit global maba presensi: %s", e)
            
    # 2. Update Local Group Messages
    extra_data_str = sess.get("extra_data")
    if extra_data_str:
        try:
            extra_data = json.loads(extra_data_str)
            kb = None
            if not closed:
                kb = InlineKeyboardMarkup([[InlineKeyboardButton("✅ Hadir", callback_data=f"sh:{session_id}")]])
            
            for group_id, info in extra_data.items():
                g_chat_id = info.get("chat_id")
                g_msg_id = info.get("msg_id")
                if not g_chat_id or not g_msg_id:
                    continue
                
                # Filter records for this group only
                group_records = []
                for r in records:
                    profile = json.loads(r["profile_json"] or "{}")
                    mg = str(profile.get("maba_group", ""))
                    if mg == group_id:
                        group_records.append(r)
                
                # Create customized title for the group
                from bot.settings import MABA_GROUP_NAMES
                g_name = MABA_GROUP_NAMES.get(int(group_id), group_id) if group_id.isdigit() else group_id
                
                # Fake a session dict for formatting with custom title
                local_sess = dict(sess)
                local_sess["title"] = f"Presensi Harian Ospek - Kelompok {g_name}"
                
                text_local = _format_presensi_block(local_sess, group_records, closed=closed, show_record_times=False)
                
                try:
                    await context.bot.edit_message_text(
                        chat_id=g_chat_id,
                        message_id=g_msg_id,
                        text=text_local[:4000],
                        parse_mode="HTML",
                        reply_markup=kb,
                    )
                except Exception as e:
                    log.debug(f"edit local maba presensi for group {group_id}: {e}")
        except json.JSONDecodeError:
            pass


async def _send_presensi_dm(context: ContextTypes.DEFAULT_TYPE, uid: int, text: str) -> None:
    try:
        await context.bot.send_message(
            chat_id=uid,
            text=text,
        )
    except Exception as e:
        log.warning("DM presensi ke %s: %s", uid, e)


def _classes_keyboard(allowed_class_ids: list[str] | None = None) -> InlineKeyboardMarkup:
    rows = []
    allowed_set = set(allowed_class_ids) if allowed_class_ids is not None else None
    
    items = CHOICES.get("classes", []) + CHOICES.get("clubs", [])
    
    for item in items:
        cid = str(item.get("id", ""))
        if allowed_set is not None and cid not in allowed_set and canonical_choice_id("classes", cid) not in allowed_set:
            continue
        lab = str(item.get("label", cid))
        rows.append([InlineKeyboardButton(lab, callback_data=f"o:{cid}"[:64])])
        
    if allowed_set is None or "staff_manual" in allowed_set:
        rows.append([InlineKeyboardButton("Charya", callback_data="o:staff_manual")])
        
    if allowed_set is None or "bem_manual" in allowed_set:
        rows.append([InlineKeyboardButton("Yaksa", callback_data="o:bem_manual")])
        
    if allowed_set is None or "event_bebas" in allowed_set:
        rows.append([InlineKeyboardButton("Umum", callback_data="o:event_bebas")])
        
    rows.append([InlineKeyboardButton("⬅️ Batal", callback_data="cancel_action")])
    return InlineKeyboardMarkup(rows)


async def cmd_buka_presensi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    profile = profile_from_row(row) if row else {}
    if not row or not _can_act_on_presensi(row, profile):
        await update.message.reply_text(
            "Akun kamu belum diizinkan atau belum terdaftar untuk membuka presensi."
        )
        return
    allowed_class_ids = presence_allowed_class_ids(row["role"], profile)
    if allowed_class_ids is not None and not allowed_class_ids:
        await update.message.reply_text(
            "Lengkapi profil kamu di /lengkapi agar memiliki akses untuk presensi.",
        )
        return
    await update.message.reply_text(
        "Pilih jenis sesi presensi:",
        reply_markup=_classes_keyboard(allowed_class_ids),
    )


async def cmd_tutup_presensi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    profile = profile_from_row(row) if row else {}
    if not row or not _can_act_on_presensi(row, profile):
        await update.message.reply_text("Tidak diizinkan.")
        return
    if not context.args or not context.args[0].isdigit():
        await update.message.reply_text("Pakai: <code>/presensi tutup &lt;id_sesi&gt;</code>")
        return
    sid = int(context.args[0])
    sess = await db.get_attendance_session(conn, sid)
    if not sess:
        await update.message.reply_text("Sesi tidak ditemukan.")
        return
    allowed = presence_allowed_class_ids(row["role"], profile)
    if allowed is not None and sess["class_id"] not in allowed:
        await update.message.reply_text(
            "Sesi ini di luar lingkup presensi kamu.",
        )
        return

    if sess["class_id"] == "event_bebas":
        from bot.settings import is_admin_elevated
        opened_by = int(sess.get("opened_by") or 0)
        if (
            row["role"] not in (ROLE_OWNER, ROLE_ADMIN)
            and not is_admin_elevated(update.effective_user.id)
            and opened_by != update.effective_user.id
        ):
            await update.message.reply_text(
                "Hanya pembuat sesi atau Admin/Owner yang dapat menutup presensi umum ini."
            )
            return
        
    if sess["class_id"] == "staff_auto" and sess["opened_by"] in (0, OWNER_ID):
        await update.message.reply_text(
            "Sesi otomatis ini tidak dapat ditutup secara manual. Sesi ini akan ditutup secara otomatis pada pukul 23:59."
        )
        return
    if sess["closed_at"] is not None:
        await update.message.reply_text(
            f"Sesi <code>{sid}</code> sudah ditutup sebelumnya.",
        )
        return
    opened_by = int(sess["opened_by"])
    await db.close_attendance_session(conn, sid)
    await db.add_audit(conn, update.effective_user.id, "presensi_close", f"session={sid}")
    sess2, records = await db.attendance_recap_session(conn, sid)
    recap_dm = _format_presensi_block(
        sess2, records, closed=True, show_record_times=True
    )
    recap_dm = f"📩 <b>Rekap presensi (DM)</b>\n\n{recap_dm}"
    if opened_by != 0:
        await _send_presensi_dm(context, opened_by, recap_dm[:4000])
    # Admin/owner juga dapat rekap saat sesi ditutup.
    for mid in await db.list_moderator_telegram_ids(conn):
        if mid == opened_by:
            continue
        await _send_presensi_dm(context, mid, recap_dm[:4000])
        
    c_lab = _class_label(sess["class_id"])
    for r in records:
        t_uid = r["telegram_id"]
        status = dict(r).get("status", "hadir")
        
        status_label = "Hadir" if status == "hadir" else "Izin"
        
        if sess["class_id"] == "staff_auto":
            notif = f"Sesi presensi otomatis <b>{c_lab}</b> telah ditutup."
        elif sess["class_id"] == "maba_auto":
            from bot.settings import AGRA_REWARD_MABA_AUTO
            notif = f"Sesi presensi <b>{c_lab}</b> telah ditutup.\nKamu mendapatkan <b>{AGRA_REWARD_MABA_AUTO} Agra</b> (Status: {status_label})."
        elif sess["class_id"] == "event_bebas":
            notif = f"Sesi presensi <b>{c_lab}</b> telah ditutup."
        else:
            amt = AGRA_REWARD_CLASS_HADIR if status == "hadir" else AGRA_REWARD_CLASS_IZIN
            notif = f"Sesi presensi <b>{c_lab}</b> telah ditutup.\nKamu mendapatkan <b>{amt} Agra</b> (Status: {status_label})."
            
        await _send_presensi_dm(context, t_uid, notif)

    if sess["class_id"] == "maba_auto":
        await refresh_maba_presensi_announcement(context, db, conn, sid)
    else:
        await refresh_presensi_announcement(context, db, conn, sid)
        
    await update.message.reply_text(f"Sesi <code>{sid}</code> ditutup.")


async def cmd_hadir(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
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
    user_classes = classes_for_presensi(profile, row["role"])
    
    if row["role"] in (ROLE_INTERNAL, ROLE_ADMIN, ROLE_OWNER):
        user_classes.append("staff_manual")
    if row["role"] in (ROLE_BEM, ROLE_ADMIN, ROLE_OWNER) or is_acharyata_profile(profile):
        user_classes.append("bem_manual")
    if row["role"] != "public":
        user_classes.append("event_bebas")
        # NOTE: staff_auto is specifically excluded here to enforce button click
        
    if not user_classes:
        await update.message.reply_text(
            "Lengkapi profil kamu (/lengkapi) agar bisa melakukan presensi."
        )
        return

    sess = None
    if context.args:
        arg = context.args[0].strip()
        if arg.isdigit():
            target_sess = await db.get_attendance_session(conn, int(arg))
            if target_sess and target_sess["closed_at"] is None:
                if target_sess["class_id"] in user_classes or row["role"] in (ROLE_OWNER, ROLE_ADMIN):
                    sess = target_sess
        else:
            if arg in user_classes or row["role"] in (ROLE_OWNER, ROLE_ADMIN):
                sess = await db.get_open_session_for_classes(conn, [arg])

    if not sess:
        primary_classes = [c for c in user_classes if c != "event_bebas"]
        if primary_classes:
            sess = await db.get_open_session_for_classes(conn, primary_classes)
        if not sess and "event_bebas" in user_classes:
            sess = await db.get_open_session_for_classes(conn, ["event_bebas"])

    if not sess:
        await update.message.reply_text(
            "Tidak ada sesi presensi aktif yang relevan."
        )
        return
    ok, msg, added = await _record_hadir(
        db, conn, sess["id"], uid, row["role"], user_classes, status="hadir"
    )
    await update.message.reply_text(msg)
    if ok:
        if sess["class_id"] == "maba_auto":
            await refresh_maba_presensi_announcement(context, db, conn, sess["id"])
        else:
            await refresh_presensi_announcement(context, db, conn, sess["id"])
        await _send_presensi_dm(context, uid, msg)


async def _record_hadir(
    db, conn, session_id: int, uid: int, role: str, user_classes: list[str], status: str = "hadir"
):
    cur = await conn.execute(
        "SELECT * FROM attendance_sessions WHERE id = ?", (session_id,)
    )
    sess = await cur.fetchone()
    if not sess or sess["closed_at"] is not None:
        return False, "Sesi tidak valid atau sudah ditutup.", False
    if int(sess.get("opened_by") or 0) == uid and sess["class_id"] not in ("staff_auto", "maba_auto", "staff_manual", "bem_manual", "event_bebas"):
        return False, "Anda tidak perlu mengisi presensi untuk sesi yang Anda buka sendiri.", False
    if (
        sess["class_id"] not in user_classes
        and role not in (ROLE_OWNER, ROLE_ADMIN)
    ):
        return False, "Sesi ini di luar akses presensi kamu.", False
    changed, old_status = await db.record_attendance(conn, session_id, uid, status)
    status_label = "Hadir" if status == "hadir" else "Izin"
    
    if changed:
        diff = 0
        if sess["class_id"] == "staff_auto":
            # Only Hadir is possible for staff_auto
            diff = AGRA_REWARD_STAFF_AUTO if status == "hadir" else 0
        elif sess["class_id"] == "maba_auto":
            from bot.settings import AGRA_REWARD_MABA_AUTO
            diff = AGRA_REWARD_MABA_AUTO if status == "hadir" else 0
        elif sess["class_id"] == "event_bebas":
            diff = 0
        else:
            if status == "hadir":
                diff = AGRA_REWARD_CLASS_HADIR if not old_status else (AGRA_REWARD_CLASS_HADIR - AGRA_REWARD_CLASS_IZIN)
            elif status == "izin":
                diff = AGRA_REWARD_CLASS_IZIN if not old_status else (AGRA_REWARD_CLASS_IZIN - AGRA_REWARD_CLASS_HADIR)
            
        if diff != 0:
            if diff < 0:
                current_agra = await db.agra_total(conn, uid)
                max_deduct = min(abs(diff), max(0, current_agra))
                diff = -max_deduct
            if diff != 0:
                c_lab = _class_label(sess["class_id"])
                desc = f"Presensi otomatis {status_label} sesi {c_lab}"
                await db.add_agra(
                    conn,
                    target_id=uid,
                    actor_id=uid,
                    amount=diff,
                    description=desc,
                    chat_id=None,
                    message_id=None
                )

        agra_text = f" (+{diff} Agra)" if sess["class_id"] not in ("event_bebas",) and diff > 0 else ""
        if old_status:
            return True, f"✅ Status diubah dari {old_status.title()} menjadi {status_label} untuk sesi {_class_label(sess['class_id'])}.{agra_text}", True
        return True, f"✅ Presensi sesi {_class_label(sess['class_id'])} tercatat sebagai {status_label}. Terima kasih.{agra_text}", True
    return True, f"Status kamu tetap {status_label} di sesi ini: {_class_label(sess['class_id'])}.", False


async def cmd_sesi_aktif(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row:
        return
    profile = profile_from_row(row)
    if not _can_act_on_presensi(row, profile) and not can_report(row["role"], profile):
        await update.message.reply_text(
            "Hanya admin/owner/dosen/coach, atau dekan (dengan fakultas lingkup)."
        )
        return
    allowed = presence_allowed_class_ids(row["role"], profile)
    if allowed is not None and not allowed:
        await update.message.reply_text(
            "Lengkapi profil kamu di /lengkapi untuk melihat sesi relevan.",
        )
        return

    open_sess = await db.recent_open_sessions(conn, 20)
    # Sembunyikan staff_auto dari daftar sesi
    open_sess = [s for s in open_sess if s["class_id"] != "staff_auto"]
    
    if allowed is not None:
        if row["role"] in (ROLE_INTERNAL, ROLE_ADMIN, ROLE_OWNER):
            open_sess = [s for s in open_sess if s["class_id"] in allowed or s["class_id"] == "staff_manual"]
        else:
            open_sess = [s for s in open_sess if s["class_id"] in allowed]
    if not open_sess:
        await update.message.reply_text("Tidak ada sesi presensi aktif.")
        return
    lines = ["<b>Sesi presensi aktif</b>"]
    for s in open_sess:
        lines.append(
            f"• <code>#{s['id']}</code> {_class_label(s['class_id'])} — buka {format_local_time(s['opened_at'])}"
        )
    lines.append("\nTutup dengan <code>/presensi tutup &lt;id&gt;</code>")
    await update.message.reply_text("\n".join(lines))


async def cmd_rekap_hadir(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row:
        return
    profile = profile_from_row(row)
    if not context.args:
        await update.message.reply_text(
            "Pakai: <code>/presensi rekap &lt;id_sesi&gt;</code> atau <code>/presensi rekap all</code> atau <code>/presensi rekap total</code>",
        )
        return

    arg = context.args[0]
    allowed_class_ids = presence_allowed_class_ids(row["role"], profile)
    if allowed_class_ids is not None:
        if row["role"] in (ROLE_INTERNAL, ROLE_ADMIN, ROLE_OWNER):
            allowed_class_ids.extend(["staff_manual", "staff_auto"])
            
    if allowed_class_ids is not None and not allowed_class_ids:
        await update.message.reply_text(
            "Belum ada lingkup presensi di profil kamu untuk direkap.",
        )
        return

    if arg in ("all", "total"):
        # Lecturer hanya boleh lihat matkul yang dia ampu.
        if arg == "all":
            if allowed_class_ids is None:
                cur = await conn.execute(
                    """
                    SELECT
                        s.id,
                        s.class_id,
                        s.opened_at,
                        s.closed_at,
                        s.opened_by,
                        u.profile_json AS opener_profile_json,
                        u.first_name AS opener_first_name
                    FROM attendance_sessions s
                    LEFT JOIN users u ON u.telegram_id = s.opened_by
                    ORDER BY s.id DESC
                    """
                )
                sessions = await cur.fetchall()
            else:
                placeholders = ",".join("?" * len(allowed_class_ids))
                cur = await conn.execute(
                    f"""
                    SELECT
                        s.id,
                        s.class_id,
                        s.opened_at,
                        s.closed_at,
                        s.opened_by,
                        u.profile_json AS opener_profile_json,
                        u.first_name AS opener_first_name
                    FROM attendance_sessions s
                    LEFT JOIN users u ON u.telegram_id = s.opened_by
                    WHERE s.class_id IN ({placeholders})
                    ORDER BY s.id DESC
                    """,
                    allowed_class_ids,
                )
                sessions = await cur.fetchall()

            if not sessions:
                await update.message.reply_text("Belum ada sesi presensi.")
                return

            lines = ["<b>Rekap presensi (semua sesi)</b>"]
            for s in sessions:
                closed_at = s["closed_at"]
                opener_name = None
                if s["opener_profile_json"]:
                    try:
                        opener_json = json.loads(s["opener_profile_json"] or "{}")
                        opener_name = opener_json.get("full_name")
                    except Exception:
                        opener_name = None
                if not opener_name:
                    opener_name = s["opener_first_name"] or str(s["opened_by"])
                lines.append(
                    f"• <code>{format_local_date(s['opened_at'])} #{s['id']} </code>{html.escape(_class_label(s['class_id']))} | "
                    f"<i>{html.escape(str(opener_name))}</i>"
                )
            await update.message.reply_text("\n".join(lines)[:4000])
            return

        # arg == "total"
        if allowed_class_ids is None:
            cur = await conn.execute(
                """
                SELECT class_id, COUNT(*) as session_count
                FROM attendance_sessions
                WHERE closed_at IS NOT NULL
                GROUP BY class_id
                ORDER BY session_count DESC
                """
            )
            rows = await cur.fetchall()
        else:
            placeholders = ",".join("?" * len(allowed_class_ids))
            cur = await conn.execute(
                f"""
                SELECT class_id, COUNT(*) as session_count
                FROM attendance_sessions
                WHERE closed_at IS NOT NULL
                  AND class_id IN ({placeholders})
                GROUP BY class_id
                ORDER BY session_count DESC
                """,
                allowed_class_ids,
            )
            rows = await cur.fetchall()

        if not rows:
            await update.message.reply_text("Belum ada rekap sesi yang sudah ditutup.")
            return

        lines = ["<b>Rekap presensi per matkul</b>"]
        for r in rows:
            lines.append(f"• {int(r['session_count'])} sesi — {_class_label(r['class_id'])}")
        await update.message.reply_text("\n".join(lines)[:4000])
        return

    if not arg.isdigit():
        await update.message.reply_text(
            "Pakai: <code>/rekap_hadir &lt;id_sesi&gt;</code> atau <code>/rekap_hadir all</code> atau <code>/rekap_hadir total</code>",
        )
        return

    sid = int(arg)
    sess, records = await db.attendance_recap_session(conn, sid)
    if not sess:
        await update.message.reply_text("Sesi tidak ada.")
        return
        
    can_rekap = can_rekap_hadir_session(row, profile, sess["class_id"])
    if sess["class_id"] in ("staff_manual", "staff_auto") and row["role"] in (ROLE_INTERNAL, ROLE_ADMIN, ROLE_OWNER):
        can_rekap = True
    if sess["class_id"] == "bem_manual" and (row["role"] in (ROLE_BEM, ROLE_ADMIN, ROLE_OWNER) or is_acharyata_profile(profile)):
        can_rekap = True
    if sess["class_id"] == "event_bebas" and row["role"] != "public":
        can_rekap = True
        
    if not can_rekap:
        await update.message.reply_text(
            "Kamu tidak punya akses rekap untuk sesi ini."
        )
        return
    hadir_records = [r for r in records if dict(r).get("status", "hadir") == "hadir"]
    izin_records = [r for r in records if dict(r).get("status", "hadir") == "izin"]

    lines = [
        f"<b>Rekap presensi</b> sesi <code>{sid}</code>",
        f"Sesi: {html.escape(_class_label(sess['class_id']))}",
        f"Dibuka: {format_local_time(sess['opened_at'])}",
        f"Ditutup: {format_local_time(sess['closed_at']) if sess['closed_at'] else '— (aktif)'}",
        "",
        f"<b>Hadir ({len(hadir_records)} orang)</b>",
    ]
    for r in hadir_records:
        pj = profile_from_row(r)
        name = pj.get("full_name") or r["first_name"] or str(r["telegram_id"])
        name = html.escape(str(name))
        lines.append(
            f"• {name} — <code>{format_time_only(r['recorded_at'])}</code>"
        )
        
    lines.append("")
    lines.append(f"<b>Izin ({len(izin_records)} orang)</b>")
    for r in izin_records:
        pj = profile_from_row(r)
        name = pj.get("full_name") or r["first_name"] or str(r["telegram_id"])
        name = html.escape(str(name))
        lines.append(
            f"• {name} — <code>{format_time_only(r['recorded_at'])}</code>"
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


async def cb_open_presensi(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data or not q.from_user or not q.message:
        return
    await q.answer("Membuka sesi…")
    class_id = q.data.split(":", 1)[1]
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, q.from_user.id)
    profile = profile_from_row(row) if row else {}
    if not row or not _can_act_on_presensi(row, profile):
        await q.edit_message_text("Tidak diizinkan.")
        return
    allowed = presence_allowed_class_ids(row["role"], profile)
    if allowed is not None and class_id not in allowed:
        await q.edit_message_text("Pilihan ini di luar lingkup presensi kamu.")
        return

    # Cek apakah sesi untuk kelas ini sudah aktif
    existing = await db.get_open_session_for_class(conn, class_id)
    if existing:
        c_lab = _class_label(class_id)
        await q.edit_message_text(
            f"⚠️ Sesi presensi untuk <b>{html.escape(c_lab)}</b> sudah dibuka sebelumnya (ID: <code>#{existing['id']}</code>).\n\n"
            f"Tutup sesi tersebut terlebih dahulu dengan <code>/presensi tutup {existing['id']}</code> sebelum membuka sesi baru.",
            parse_mode="HTML"
        )
        return

    sid = await db.open_attendance_session(
        conn,
        class_id=class_id,
        title="",
        opened_by=q.from_user.id,
        chat_id=q.message.chat_id,
    )
    await db.add_audit(
        conn, q.from_user.id, "presensi_open", f"session={sid} class={class_id}"
    )
    sess = await db.get_attendance_session(conn, sid)
    _, records = await db.attendance_recap_session(conn, sid)
    text = _format_presensi_block(
        sess, records, closed=False, show_record_times=False
    )
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(
                    "✅ Hadir", callback_data=f"h:{sid}"[:32]
                ),
                InlineKeyboardButton(
                    "⏸️ Izin", callback_data=f"i:{sid}"[:32]
                )
            ]
        ]
    )
    await q.edit_message_text(
        text[:4000],
        parse_mode="HTML",
        reply_markup=kb,
    )
    await db.set_attendance_announce_message(
        conn, sid, q.message.message_id
    )


async def cmd_test_auto(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or row["role"] not in (ROLE_OWNER, ROLE_ADMIN):
        await update.message.reply_text("Hanya Owner/Admin yang bisa menggunakan ini.")
        return
        
    from bot.jobs import daily_staff_attendance_open
    sid = await daily_staff_attendance_open(context, opened_by=update.effective_user.id)
    await update.message.reply_text(f"✅ Trigger presensi harian otomatis telah dijalankan secara manual.\n\nSesi ID: <code>{sid}</code>\nAnda bisa menutupnya dengan <code>/presensi tutup {sid}</code>")


async def cmd_test_maba_auto(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    if not row or row["role"] not in (ROLE_OWNER, ROLE_ADMIN):
        await update.message.reply_text("Hanya Owner/Admin yang bisa menggunakan ini.")
        return
        
    from bot.jobs import daily_maba_attendance_open
    sid = await daily_maba_attendance_open(context)
    if not sid:
        await update.message.reply_text("Gagal membuka presensi maba (Mungkin ospek_mode mati atau channel tidak di set).")
        return
    await update.message.reply_text(f"✅ Trigger presensi maba otomatis telah dijalankan secara manual.\n\nSesi ID: <code>{sid}</code>\nAnda bisa menutupnya dengan <code>/presensi tutup {sid}</code>")


async def cb_attendance_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not q or not q.data or not q.from_user:
        return
    action = q.data.split(":")[0]
    sid_s = q.data.split(":", 1)[1]
    if not sid_s.isdigit():
        return
    sid = int(sid_s)
    conn = _conn(context)
    db = _db(context)
    uid = q.from_user.id
    row = await user_row(conn, db, uid)
    if not row:
        await q.answer("Ketik /start dulu.", show_alert=True)
        return
        
    sess = await db.get_attendance_session(conn, sid)
    if not sess:
        await q.answer("Sesi tidak ditemukan.", show_alert=True)
        return
        
    profile = profile_from_row(row)
    user_classes = classes_for_presensi(profile, row["role"])
    
    if action == "sh":
        if sess["class_id"] == "staff_auto":
            if row["role"] not in (ROLE_INTERNAL, ROLE_ADMIN, ROLE_OWNER):
                await q.answer("Hanya untuk staf.", show_alert=True)
                return
            user_classes.append("staff_auto")
        elif sess["class_id"] == "maba_auto":
            from bot.database import ROLE_MABA
            if row["role"] != ROLE_MABA:
                await q.answer("Hanya untuk maba.", show_alert=True)
                return
            user_classes.append("maba_auto")
            
    if row["role"] in (ROLE_INTERNAL, ROLE_ADMIN, ROLE_OWNER):
        user_classes.append("staff_manual")
    if row["role"] in (ROLE_BEM, ROLE_ADMIN, ROLE_OWNER) or is_acharyata_profile(profile):
        user_classes.append("bem_manual")
    if row["role"] != "public":
        user_classes.append("event_bebas")
        
    if not user_classes:
        await q.answer("Lengkapi profil kamu.", show_alert=True)
        return
    status = "hadir" if action in ("h", "sh") else "izin"
    ok, msg, _ = await _record_hadir(
        db, conn, sid, uid, row["role"], user_classes, status=status
    )
    if ok:
        await q.answer()
        if sess["class_id"] == "maba_auto":
            await refresh_maba_presensi_announcement(context, db, conn, sid)
        else:
            await refresh_presensi_announcement(context, db, conn, sid)
        await _send_presensi_dm(context, uid, msg)
    else:
        await q.answer(msg, show_alert=True)
        
    try:
        if q.message and q.message.chat.type == "private":
            await q.edit_message_reply_markup(reply_markup=None)
    except Exception:
        pass


async def cmd_presensi_router(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.effective_user or not update.message:
        return
    
    conn = _conn(context)
    db = _db(context)
    row = await user_row(conn, db, update.effective_user.id)
    role = row["role"] if row else ROLE_STUDENT
    prof = profile_from_row(row) if row else {}
    
    if not context.args:
        allowed_classes = presence_allowed_class_ids(role, prof)
        can_open_presensi = allowed_classes is None or len(allowed_classes) > 0
        
        lines = ["<b>Sistem Presensi</b>"]
        
        if can_report(role, prof) or can_open_presensi:
            if can_open_presensi:
                lines.append("<code>/presensi buka</code> — Buka sesi presensi")
                lines.append("<code>/presensi tutup [id_sesi]</code> — Tutup sesi")
            
            if role in (ROLE_OWNER, ROLE_ADMIN):
                lines.append("<code>/presensi testauto</code> — Test presensi harian staf")
                lines.append("<code>/presensi test_maba_auto</code> — Test presensi harian maba")
            
            lines.append("<code>/presensi sesi</code> — Sesi aktif" + (" <i>(terfilter)</i>" if allowed_classes is not None else ""))
            lines.append("<code>/presensi rekap</code> — Rekap kehadiran")
            
            if profile_has_capability(prof, "major_classes") or profile_has_capability(prof, "general_classes"):
                lines.append("\n<i>Catatan: pastikan profil kamu sudah lengkap di /lengkapi.</i>")
            elif profile_has_capability(prof, "dekan"):
                lines.append("\n<i>Catatan Dekan: data presensi otomatis terfilter ke fakultas lingkup.</i>")
        else:
            lines.append("<code>/presensi hadir</code> — Presensi ke sesi aktif")
            lines.append("<code>/presensi sesi</code> — Lihat daftar sesi aktif")
        
        await update.message.reply_text("\n".join(lines))
        return
        
    subcmd = context.args[0].lower()
    original_args = context.args[:]
    context.args = context.args[1:]
    try:
        if subcmd == "buka": await cmd_buka_presensi(update, context)
        elif subcmd == "tutup": await cmd_tutup_presensi(update, context)
        elif subcmd == "sesi": await cmd_sesi_aktif(update, context)
        elif subcmd == "rekap": await cmd_rekap_hadir(update, context)
        elif subcmd == "hadir": await cmd_hadir(update, context)
        elif subcmd == "testauto": await cmd_test_auto(update, context)
        elif subcmd == "test_maba_auto": await cmd_test_maba_auto(update, context)
        else: await update.message.reply_text("Sub-command Presensi tidak ditemukan. Ketik /presensi untuk panduan.")
    finally:
        context.args = original_args
