# Task 182: Guard Undangan Grup Non-Owner, Daftar Grup Aktif (+ Link), & Kick Bot (Owner-Only)

## Latar Belakang
Owner membutuhkan kontrol penuh atas keanggotaan bot di grup Telegram:
1. Bot otomatis keluar jika diundang ke grup oleh pengguna selain Owner.
2. Daftar grup mana saja yang saat ini diikuti bot beserta tautan grupnya (jika dapat diambil oleh bot).
3. Fitur untuk mengeluarkan (kick) bot dari grup tertentu, seluruhnya dengan akses khusus Owner.

## Implementasi Teknis
- **`bot/handlers/messages.py`**:
  - Menambahkan helper `_is_chat_member_active` dan memperbarui `on_my_chat_member` (`ChatMemberHandler.MY_CHAT_MEMBER`).
  - Saat `chat.type in ("group", "supergroup")` dan transisi menunjukkan bot baru bergabung (`not was_active and is_active`), sistem memvalidasi `from_user.id` terhadap `settings.OWNER_ID`.
  - Jika pengundang bukan Owner: bot mengirim pemberitahuan singkat (best-effort), memanggil `leave_chat(chat.id)`, mencatat `is_active=False` via `db.upsert_bot_chat`, dan mengirim laporan ke DM Owner.
  - Promosi/perubahan status bot pada grup yang sudah aktif (`was_active and is_active`) serta `channel` tidak memicu auto-leave.
- **`bot/handlers/commands.py`**:
  - Menambahkan `_fetch_group_info_and_link`, `_build_bot_groups_view` (paginasi 8 grup/halaman, resolusi `t.me/<username>` -> `chat.invite_link` -> `export_chat_invite_link` fallback, serta auto-cleanup grup yang sudah `Forbidden`/`chat not found`), dan `_kick_bot_from_group`.
  - Menambahkan `cmd_bot_groups` (`/grup`, `/groups`, `/listgrup`), `cmd_kick_bot` (`/kickbot`, `/leavegrup`, `/keluargrup`), dan `cb_bot_groups` (`^botgrp:`) dengan konfirmasi sebelum keluar grup.
  - Seluruh command dan callback memeriksa `is_owner(...)` secara ketat.
  - Menambahkan entri `/grup` & `/kickbot` di panduan `cmd_help_owner`.
- **`bot/handlers/register.py`**:
  - Mendaftarkan `CommandHandler` untuk `/grup` (+ alias) dan `/kickbot` (+ alias), serta `CallbackQueryHandler(commands.cb_bot_groups, pattern="^botgrp:")` sebelum catch-all `on_callback`.
- **`tests/test_bot_groups.py`**:
  - Menambahkan 10 unit test offline untuk auto-leave non-owner, stay saat owner mengundang, stay saat promosi admin pada grup aktif, pengecualian channel, akses owner-only, pengambilan link publik/invite/fallback/auto-cleanup, paginasi, keamanan & alur konfirmasi callback `botgrp:`, validasi & eksekusi `/kickbot`, serta registrasi handler di `register_all`.
- **`docs/architecture.md` & `docs/commands.md`**:
  - Memperbarui dokumentasi arsitektur poin 27 dan daftar perintah Owner.

## Verifikasi
- `venv/bin/python -m py_compile bot/handlers/messages.py bot/handlers/commands.py bot/handlers/register.py tests/test_bot_groups.py`: **exit code 0**.
- `venv/bin/python -m unittest tests/test_bot_groups.py tests/test_startup_notify.py -v`: **16 tests OK**.
- `venv/bin/python tests/test_help_and_export_json.py`: **ALL TESTS PASSED! (5/5 Suites)**.
