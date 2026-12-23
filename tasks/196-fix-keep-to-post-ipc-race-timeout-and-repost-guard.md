# Task 196: Perbaikan Bug IPC Race Condition, Timeout, FloodWait & Anti-Repost Guard Keep-to-Poster

## Latar Belakang
Audit jalur penjadwalan dan eksekusi posting `KEEP_CH_ID` → `POST_CH_ID` (`bot/jobs.py` & `checker.py`) menemukan 4 celah bug pada jalur IPC (digunakan ketika `USERBOT_SESSION` kosong di `.env`). Jadwal `KEEP_KLOTER_TIMES = ((15, 0), (17, 59), (19, 0), (22, 5))` sendiri sudah tepat dan terverifikasi untuk timezone `Asia/Jakarta`.

## Perubahan Teknis
1. **`bot/jobs.py` — `_try_keep_to_post_via_ipc`**:
   - Menaikkan default `claim_timeout` dari `8.0` → `20.0` detik dan `total_timeout` dari `120.0` → `240.0` detik.
   - Mengecek `rowcount` saat transisi atomik `UPDATE userbot_requests SET status = 'ERROR', result = 'NO_CHECKER_RESPONSE' ... WHERE id = ? AND status = 'PENDING'`. Jika `rowcount == 0` (artinya `checker.py` baru saja mengklaim baris), `main.py` melanjutkan polling alih-alih membuka `Client("checker")` secara bersamaan (mencegah `database is locked` & double-post).
   - Mendukung field opsional ke-4 `<skip_ids>` pada action `KEEP_TO_POST:<last_fwd_id>:<bot_id>[:<skip_ids>]`.
2. **`bot/jobs.py` — `execute_keep_to_post` & `run_keep_forward_with_client`**:
   - Menaikkan timeout tunggu `lock.acquire()` kloter otomatis dari `120.0` → `240.0` detik.
   - Menambahkan parameter opsional `skip_ids` pada `run_keep_forward_with_client`.
   - Menambahkan *repost guard* ringan via `bot_settings` (`keep_undeleted_fwd_ids`): hanya ditulis jika ada pesan terforward di atas `safe_last_fwd_id` yang gagal dihapus oleh userbot maupun Bot API. ID tersebut dilewati pada kloter berikutnya sambil tetap me-retry `failed_id`, lalu otomatis dibersihkan saat `safe_last_fwd_id` maju melewatinya.
3. **`checker.py`**:
   - Mengubah `FloodWait` di `promo_verifications` (story & LPM) dari `await asyncio.sleep(e.value)` yang memblokir seluruh loop menjadi non-blocking backoff (`promo_backoff_until`), sehingga `process_userbot_requests` (termasuk `KEEP_TO_POST`) tidak tertahan.
   - Mengurai field opsional ke-4 `skip_ids` pada aksi `KEEP_TO_POST` dan meneruskannya ke `run_keep_forward_with_client`.
4. **Pengujian & Dokumentasi**:
   - Menambah 4 unit test baru di `tests/test_post_keep_and_schedules.py`.
   - Memperbarui bagian #21 di `docs/architecture.md`.

## Verifikasi
- `python -m py_compile bot/jobs.py checker.py tests/test_post_keep_and_schedules.py` — OK.
- `python -m pytest tests/test_post_keep_and_schedules.py tests/test_keep_forwarder.py tests/test_pfp_poster_qa_deep.py -v` — **48 passed**.

## Catatan Deploy
Karena perubahan menyentuh kedua sisi IPC (`bot/jobs.py` dan `checker.py`), setelah pull di VPS pastikan **kedua** proses (`main.py` dan `checker.py`) di-restart.
