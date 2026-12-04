# Task 192: Perbaikan Eksekusi Trigger di PM Owner/Admin & Rendering HTML

## Masalah & Penyebab (Root Cause)
1. **Trigger tidak membalas di PM Owner/Admin**: Di `on_private_message` (`bot/handlers/messages.py`), pengecekan `if row and row["role"] in ("owner", "admin"): return` dijalankan **sebelum** `check_and_execute_trigger(...)`. Akibatnya, baik pemanggilan keyword trigger (mis. `dhruva logo`, `dhruva pdn`) maupun proses pembuatan draft `/trigger add` di PM langsung dihentikan sebelum sempat menyentuh modul trigger.
2. **Tag HTML pada isi trigger tampil mentah**: `check_and_execute_trigger` (`bot/handlers/triggers.py`) mengirim balasan dengan `parse_mode=None`, padahal isi trigger yang tersimpan memakai tag HTML (`<b>`, `<code>`, `<i>`).
3. **Isolasi draft & efisiensi query**: `trigger_draft` belum memeriksa `chat_id` tempat draft dimulai, serta teks kosong tetap mengeksekusi query `SELECT` ke Turso.

## Solusi
- **`bot/handlers/messages.py`**: Memindahkan `check_and_execute_trigger` sebelum `if row and row["role"] in ("owner", "admin"): return`, sehingga Owner/Admin bisa memicu & membuat trigger di PM sementara pesan non-trigger biasa tetap tidak diteruskan ke `PETINGGI_GID`.
- **`bot/handlers/triggers.py`**:
  - Mengirim balasan trigger dengan `parse_mode="HTML"` terlebih dahulu, lalu fallback aman ke `parse_mode=None` bila gagal parsing HTML.
  - Membatasi `trigger_draft` sesuai `chat_id` draft serta langsung `return False` bila teks kosong tanpa memanggil query ke Turso.
- **`tests/test_triggers.py`**: Menambahkan 3 unit test untuk eksekusi & isolasi trigger PM Owner, drafting PM vs grup, fallback HTML->plain text, dan skip query teks kosong.

## Verifikasi
- `venv/bin/python -m py_compile bot/handlers/messages.py bot/handlers/triggers.py tests/test_triggers.py`: **exit code 0**.
- `venv/bin/python -m unittest tests/test_triggers.py tests/test_pfp_sparse_range.py tests/test_bot_groups.py tests/test_startup_notify.py -v`: **26 tests OK**.
