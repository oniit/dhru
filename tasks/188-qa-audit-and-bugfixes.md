# Task 188: Deep QA Audit (`docs/qa.md`), Bugfixes, & Test Suite Alignment

## Latar Belakang
Sebelum melakukan *push* pembaruan ke `origin/main`, dijalankan audit QA menyeluruh mengikuti protokol [`docs/qa.md`](../docs/qa.md) meliputi inspeksi statis AST, verifikasi skema DDL vs Turso dev DB (`bot-dev-oniit`), pengujian keamanan/HTML/FSM/konkruensi, serta eksekusi penuh seluruh suite `pytest tests/`.

## Temuan QA & Perbaikan Teknis
1. **`bot/handlers/manosraya.py` (HIGH — FSM Fallback Crash & Double-Click Race)**:
   - *Akar Masalah*: `cmd_manosraya_router` memakai *synchronous* `lambda u, c: ConversationHandler.END` di `fallbacks`, yang memicu `TypeError: object int can't be used in 'await' expression` saat pengguna mengetik `/cancel` atau command lain ketika sesi aktif. Selain itu, tombol `manos:yes` belum membersihkan `reply_markup` atau mengambil `manos_message` secara atomik sebelum `await context.bot.send_message(...)`.
   - *Perbaikan*: Mengganti kedua fallback dengan coroutine `_fallback_cancel_manosraya`, membersihkan inline markup, serta melakukan `pop("manos_message", None)` sebelum pengiriman ke channel.
2. **`bot/handlers/promo.py` (MEDIUM — Tombol Batal `/promo` Mati)**:
   - *Akar Masalah*: `CallbackQueryHandler(promo_callback, pattern="^promo_set_")` tidak mencocokkan `callback_data="promo_cancel"` pada tombol `❌ Batal` menu `/promo`.
   - *Perbaikan*: Memperbarui regex handler menjadi `r"^promo_(?:set_|cancel$)"`.
3. **Sanitasi HTML Output Telegram (MEDIUM)**:
   - **`bot/handlers/messages.py`**: Menambahkan `html.escape` untuk nama, username, role, dan kode akses pada notifikasi klaim kode akses ke `OWNER_ID` dan `BACKUP_CH_ID`.
   - **`bot/handlers/attendance.py`**: Menambahkan `html.escape` pada `_class_label` dan `opener_name` pada output `/presensi rekap all`.
   - **`bot/handlers/tugas.py`**: Menambahkan `html.escape` pada `_class_label` dan `reject_reason` saat posting/update status ke `TASK_CH_ID`.
   - **`bot/handlers/commands.py`**: Menambahkan `html.escape` pada `cmd_setrole` (`full_name`, `name_str`, `uname_str`), `cmd_agratop` (`name`), `cmd_orreset_user`/`cmd_orreset_agra` (`query`), serta blok `<pre>` stdout/stderr `/pull` dan `/push`.
4. **Label Stale & Pembersihan `bot_settings` (LOW)**:
   - **`bot/handlers/pfp.py`**: Memperbarui header sub-menu Owner dari `Sub Menu Khusus Owner & Divisi PFP:` menjadi `Sub Menu Khusus Owner & Admin:`.
   - **`bot/database.py`**: Menambahkan pembersihan kunci `bot_settings` peninggalan divisi terhapus (`charyarthi_div_d_pr`, `charyarthi_div_d_pfp`, `charyarthi_div_d_warek3`) pada `ensure_choices_migrated()`.
5. **Penyelarasan Suite Pengujian (`tests/`)**:
   - **`tests/test_purva.py`**: Menyelaraskan asersi alumni (`ROLE_PURNA`) dengan kebijakan retensi NIM permanen (`prof_purna.get("student_id") == prof.get("student_id")`) sesuai `bot/database.py`, `tests/test_mass_setrole_purna.py`, dan `docs/architecture.md`.
   - **`tests/test_qa_master_audit.py`**: Menambahkan fixture `pytest` berlingkup modul (`_audit_env`, `db`, `conn`) dan `__test__ = False` pada `TestReporter` agar seluruh 9 fungsi audit dapat dijalankan langsung via `pytest tests/` selain runner `python tests/test_qa_master_audit.py`.
   - **`tests/test_qa_regression_round2.py`**: Menambahkan tes regresi untuk fallback async & proteksi double-click `manosraya`, regex `promo_cancel`, sanitasi HTML across handlers, label `/pfp`, serta pembersihan `bot_settings` migrasi.
   - **`docs/architecture.md`**: Menyinkronkan poin proteksi Manosraya dan sanitasi HTML.

## Verifikasi
- `python -m compileall -q bot checker.py main.py tests`: **exit code 0**.
- Skema Turso dev DB (`bot-dev-oniit`): **30 tabel, 53 index** terverifikasi; `ensure_choices_migrated(conn, force=True)` membersihkan `bot_settings_cleaned: 1` (`charyarthi_div_d_pr`), 0 legacy `kdo`.
- Wiring `Application` (`setup_jobs` & `setup_handlers`): **119 handler** across groups `[-1, 0, 1, 2]`, **11 scheduled jobs**.
- `python tests/test_qa_master_audit.py`: **93 PASSED, 0 FAILED, 0 UNVERIFIED** in `1.02s`.
- `python -m pytest tests/ -v --tb=short` (Turso dev DB `bot-dev-oniit`): **267 passed** (`0` gagal, `0` error, `0` skipped) in `700.36s`.
