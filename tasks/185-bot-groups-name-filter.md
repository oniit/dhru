# Task 185: Filter Nama pada Command `/grup`

## Latar Belakang
Owner ingin dapat menyaring daftar grup aktif menggunakan kata kunci nama, misalnya `/grup pravesa`, agar hanya grup yang mengandung kata tersebut yang ditampilkan beserta link dan tombol keluarnya.

## Implementasi Teknis
- **`bot/handlers/commands.py`**:
  - Menambahkan `_fold_group_query` (normalisasi NFKD/diakritik + lowercase) agar pencarian seperti `pravesa` juga cocok dengan judul bertanda diakritik (`Praveśa` / `Pravesā`).
  - Memperbarui `_build_bot_groups_view(..., name_filter=...)` untuk menyaring hasil `list_active_bot_chats` berdasarkan seluruh token kata kunci sebelum memanggil `get_chat`, menampilkan header filter, dan menyediakan tombol `📋 Semua Grup` (`botgrp:all`).
  - Menambahkan penyimpanan filter per pesan (`(chat_id, message_id)`) di `context.bot_data["botgrp_filters"]` (`OrderedDict` berbatas 200 entri) agar paginasi (`Prev`/`Next`), `Refresh`, dan alur konfirmasi keluar grup tetap mempertahankan filter aktif masing-masing pesan tanpa melebihi batas 64 byte `callback_data`.
  - Memperbarui `cmd_bot_groups`, `cb_bot_groups` (termasuk aksi `botgrp:all`), dan bantuan `/grup [nama]` di `cmd_help_owner`.
- **`docs/commands.md`**: Memperbarui dokumentasi `/grup [nama]`.
- **`tests/test_bot_groups.py`**: Menambahkan `test_cmd_bot_groups_name_filter_and_clear`.

## Verifikasi
- `venv/bin/python -m py_compile bot/handlers/commands.py tests/test_bot_groups.py`: **exit code 0**.
- `venv/bin/python -m unittest tests/test_bot_groups.py tests/test_startup_notify.py -v`: **18 tests OK**.
