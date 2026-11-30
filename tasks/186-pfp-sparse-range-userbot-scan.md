# Task 186: Pemindaian Rentang ID Jarang (*Sparse Range*) pada `/pfp` via Userbot IPC

## Latar Belakang
Pada beberapa channel sumber `/pfp`, banyak postingan lama dihapus sehingga selisih ID antara dua tautan berurutan bisa mencapai ribuan (misalnya ID `123` ke `6353`), padahal jumlah postingan aktif yang benar-benar ada hanya belasan. Sebelumnya `bot/handlers/pfp.py` langsung menolak apabila `(end_id - start_id + 1) > 100` sebelum mencoba mem-forward.

## Implementasi Teknis
- **`checker.py`**:
  - Menambahkan helper `_parse_from_chat`, `_scan_range_ids_with_userbot`, dan `_forward_ids_with_userbot` (berbagi logika untuk `FORWARD:` dan `FORWARD_IDS:` tanpa duplikasi).
  - Menambahkan aksi IPC `SCAN_RANGE:<from_chat>:<start_id>:<end_id>` yang memanggil `app.get_chat_history(from_chat, offset_id=end_id + 1, limit=150)` sehingga ribuan ID kosong dilewati di sisi server Telegram dalam satu pemanggilan, mengabaikan pesan *service*, dan mendeteksi apakah post aktif benar-benar melebihi 100.
  - Menambahkan aksi IPC `FORWARD_IDS:<from_chat>:<id1,id2,...>` untuk mem-forward daftar ID eksplisit bila diperlukan fallback userbot, serta memperpanjang `max_age` menjadi 120 detik untuk `SCAN_RANGE:` dan `FORWARD_IDS:`.
- **`bot/handlers/pfp.py`**:
  - Menambahkan `_scan_range_via_userbot_ipc` dan memperbarui `_forward_via_userbot_ipc` serta `forward_posts_to_keep` agar mendukung `message_ids` eksplisit tanpa mengubah kontrak pemanggilan default untuk rentang `<= 100`.
  - Memperbarui `cmd_pfp`: jika `total_requested <= 100`, tetap memakai jalur langsung Bot API; jika `total_requested > 100`, bot memindai post aktif melalui `_scan_range_via_userbot_ipc` setelah cek duplikasi/lock, menolak hanya apabila post aktif riilnya `> 100`, dan mem-forward hanya ID yang benar-benar ada dengan reward Agra sesuai jumlah post terforward.
- **`tests/test_pfp_sparse_range.py`**, **`tests/test_pfp.py`**, **`tests/test_pfp_qa.py`**:
  - Menambahkan 5 unit test baru untuk `SCAN_RANGE`, deteksi `>100` post aktif, `FORWARD_IDS`, dan `cmd_pfp` pada rentang jarang ribuan ID, serta menyesuaikan 2 test batas 100 post pada `test_pfp.py` dan `test_pfp_qa.py`.
- **`docs/architecture.md` & `docs/commands.md`**: Memperbarui dokumentasi IPC `/pfp` dan panduan perintah.

## Verifikasi
- `venv/bin/python -m py_compile checker.py bot/handlers/pfp.py tests/test_pfp_sparse_range.py tests/test_pfp.py tests/test_pfp_qa.py`: **exit code 0**.
- `venv/bin/python -m unittest tests/test_pfp_sparse_range.py tests/test_bot_groups.py tests/test_startup_notify.py -v`: **23 tests OK**.
- Seluruh 29 test pada `tests/test_pfp.py` dan `tests/test_pfp_qa.py` lulus (`ALL_PFP_AND_QA_TESTS_OK: 29`).
