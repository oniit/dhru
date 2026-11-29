"""
Entry point: Telegram bot (profil, Agra, presensi, role).

Salin .env.example -> .env, isi BOT_TOKEN dan OWNER_ID.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from telegram.ext import Application, ContextTypes

from bot import settings
from bot.database import Database
from bot.handlers import setup_handlers
from bot.handlers.common import sync_roles_from_env
from bot.settings import BOT_TOKEN, BACKUP_CH_ID
from bot.timefmt import format_local_time

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    level=logging.INFO,
)
log = logging.getLogger(__name__)


async def _notify_owner_startup(
    application: Application,
    *,
    via_reload_command: bool = False,
) -> None:
    """Kirim notifikasi chat ke Owner setiap kali bot start/restart (kecuali sudah teredit di PM via /reload)."""
    owner_id = int(getattr(settings, "OWNER_ID", 0) or 0)
    if owner_id == 0:
        return
    try:
        ts_str = format_local_time(time.time())
        source_label = "command /reload" if via_reload_command else "startup / restart sistem"
        await application.bot.send_message(
            chat_id=owner_id,
            text=(
                "🟢 <b>Bot aktif &amp; siap digunakan!</b>\n"
                f"• Sumber: <code>{source_label}</code>\n"
                f"• Waktu: <code>{ts_str}</code>"
            ),
            parse_mode="HTML",
        )
    except Exception as e:
        log.warning("Gagal mengirim notif startup ke owner: %s", e)


async def post_init(application: Application) -> None:
    db: Database = application.bot_data["db"]
    conn = await db.connect()
    await sync_roles_from_env(db, conn)
    application.bot_data["conn"] = conn
    log.info("Database siap.")

    owner_id = int(getattr(settings, "OWNER_ID", 0) or 0)
    notified_owner_pm = False
    via_reload_command = False
    if os.path.exists(".restart.json"):
        via_reload_command = True
        try:
            with open(".restart.json", "r") as f:
                data = json.load(f)
            await application.bot.edit_message_text(
                "✅ <b>Bot siap digunakan!</b>",
                chat_id=data["chat_id"],
                message_id=data["message_id"],
                parse_mode="HTML",
            )
            if owner_id and int(data.get("chat_id") or 0) == owner_id:
                notified_owner_pm = True
        except Exception as e:
            log.warning("Gagal mengirim notif selesai restart: %s", e)
        finally:
            try:
                os.remove(".restart.json")
            except Exception:
                pass

    if not notified_owner_pm:
        await _notify_owner_startup(application, via_reload_command=via_reload_command)


async def post_shutdown(application: Application) -> None:
    from bot.handlers.ai import close_ai_client

    try:
        await close_ai_client()
    except Exception as e:
        log.warning("Gagal menutup AI HTTP client: %s", e)

    conn = application.bot_data.get("conn")
    if conn:
        await conn.close()
        log.info("Koneksi database ditutup.")


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("Exception saat memproses update: %s", context.error, exc_info=context.error)


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit(
            "BOT_TOKEN kosong. Buat file .env di folder proyek (lihat .env.example)."
        )
    db = Database()
    from telegram.ext import Defaults
    from telegram.constants import ParseMode
    defaults = Defaults(parse_mode=ParseMode.HTML)
    application = (
        Application.builder()
        .token(BOT_TOKEN)
        .defaults(defaults)
        .post_init(post_init)
        .post_shutdown(post_shutdown)
        .build()
    )
    application.bot_data["db"] = db
    application.add_error_handler(error_handler)
    from bot.jobs import setup_jobs
    setup_jobs(application)
    setup_handlers(application, db)
    log.info("Polling dimulai…")
    from telegram import Update
    application.run_polling(drop_pending_updates=True, allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
