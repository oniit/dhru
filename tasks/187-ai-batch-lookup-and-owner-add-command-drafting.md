# Task 187: Batch Member Lookup, Reply `text_mention`, & Draf Command `/add` Siap-Copas Khusus Owner

## Latar Belakang
User menginginkan `/ai` tetap sepenuhnya *read-only* ke database, tetapi khusus Owner (`OWNER_ID`) dimaksimalkan agar dapat membalas rekapan panjang berisi daftar nama peserta kegiatan (misalnya Pekan Yatra 12) dan langsung dibuatkan satu blok command `/add <angka> @user1 @user2 | <keterangan>` siap *1x tap copy-paste*.

## Implementasi Teknis
- **`bot/handlers/ai.py`**:
  - **`lookup_dhruva_member` (Batch Lookup)**: Memisahkan `_search_directory_single` dan menambahkan parameter opsional `queries: list[str]` (maks 40 kueri per pemanggilan) pada `_tool_lookup_dhruva_member`, `_TOOL_DECLARATIONS`, dan `_execute_tool` untuk mencocokkan puluhan nama/muse sekaligus dalam 1 putaran tool dari cache direktori RAM (0 tambahan read Turso).
  - **`_extract_reply_mention_hints` & `_extract_prompt`**: Meningkatkan batas baca pesan yang dibalas menjadi `4.000` karakter (`3.600` karakter saat disertai daftar hint mention) serta mengekstrak `@username` tersembunyi dari entity `text_mention` Telegram.
  - **`_build_system_prompt` (Owner Only Command Drafting)**: Memperbarui aturan 2 dan 4 khusus ketika `settings.is_owner(uid)` terverifikasi agar AI diizinkan menyusun draf `/add` dalam 1 blok kode (`<pre><code>` / *tap-to-copy* di Telegram) sambil mengingatkan pengiriman sebagai pesan baru tanpa *reply* dan mencatat nama yang tanpa `@username`, ambigu, atau tidak ditemukan. Non-Owner tetap diblokir dari pembahasan perintah `/`.
- **`tests/test_dhru_ai.py`**: Menambahkan `test_batch_member_lookup_and_reply_mention_extraction` dan memperbarui asersi `test_system_prompt_owner_verification_classic_style_and_agra_guard`, termasuk verifikasi bahwa format `/add 150 @arya_u @sekar_u | Yatra 12` lolos parser `bot.agra_parse.parse_add_command`.
- **`docs/architecture.md` & `docs/commands.md`**: Memperbarui dokumentasi `/ai`.

## Verifikasi
- `sys_prompt_nonowner_chars=7857`, `tools_chars=1753`.
- `python -m py_compile bot/handlers/ai.py tests/test_dhru_ai.py`: **exit code 0**.
- `python -m pytest tests/test_dhru_ai.py tests/test_choices_architecture_and_migration.py tests/test_bot_groups.py tests/test_startup_notify.py tests/test_terminal_bot.py tests/test_public_menu.py tests/test_help_and_export_json.py -v`: **44 passed in 14.82s** (offline, mock & SQLite in-memory; API Gemini live tidak dipanggil).
