# Task 184: Penanganan Grup Deactivated & Migrasi pada `/grup` & `/kickbot`

## Masalah
Saat mencoba mengeluarkan bot dari grup reguler lama (mis. `-5338302830`), Telegram API mengembalikan `BadRequest: Chat is deactivated` karena grup sudah dihapus/dinonaktifkan atau telah bermigrasi ke supergroup. Sebelumnya `_is_chat_gone_error` di `bot/handlers/commands.py` hanya memeriksa `"group chat was deactivated"`, sehingga error `"Chat is deactivated"` tidak menandai baris `bot_chats` sebagai `is_active = 0`.

## Solusi
- **`bot/handlers/commands.py`**:
  - Menambahkan `"chat is deactivated"` dan `"chat was deactivated"` ke `_is_chat_gone_error`.
  - Memperbarui `_fetch_group_info_and_link` untuk mendeteksi `chat.migrate_to_chat_id` (grup lama yang sudah upgrade ke supergroup) agar otomatis menonaktifkan ID lama di `bot_chats` serta menyimpulkan `chat_type` (`group` vs `supergroup`) secara akurat saat fallback.
- **`tests/test_bot_groups.py`**:
  - Menambahkan `test_deactivated_and_migrated_group_auto_deactivated`.

## Verifikasi
- `venv/bin/python -m py_compile bot/handlers/commands.py tests/test_bot_groups.py`: **exit code 0**.
- `venv/bin/python -m unittest tests/test_bot_groups.py tests/test_startup_notify.py -v`: **17 tests OK**.
