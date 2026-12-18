# Task 193: Sentralisasi Konstanta Jadwal Kloter PFP & Penambahan Kloter 19:00 dan 22:05 WIB

## Ringkasan Perubahan
Menyatukan konfigurasi jadwal kloter otomatis Keep → Poster (`KEEP_CH_ID` → `POST_CH_ID`) ke satu konstanta terpusat serta menambah dua kloter malam pada pukul **19:00 WIB** dan **22:05 WIB**.

## Detail Teknis
1. **`bot/settings.py`**:
   - Menambahkan konstanta `KEEP_KLOTER_TIMES = ((15, 0), (17, 59), (19, 0), (22, 5))` sebagai sumber tunggal jadwal kloter dalam zona waktu WIB (`Asia/Jakarta`).
   - Menambahkan helper `format_keep_kloter_label(hour, minute)` dan `format_keep_kloter_schedule_text(...)` untuk memformat label individual dan daftar jadwal HTML Telegram.
2. **`bot/jobs.py`**:
   - `setup_jobs` kini melakukan iterasi atas `KEEP_KLOTER_TIMES` untuk mendaftarkan job `daily_keep_to_post` (`keep_to_post_1500`, `keep_to_post_1759`, `keep_to_post_1900`, `keep_to_post_2205`) beserta `data={"kloter_label": ...}`.
   - Fallback penentuan `kloter_label` dari `job.name` di `daily_keep_to_post` digeneralisasi mengikuti `KEEP_KLOTER_TIMES`.
3. **`bot/handlers/pfp.py`**:
   - Memperbarui `_PFP_OWNER_SUFFIX` dan teks panduan pengelola untuk Admin agar memakai `_PFP_SCHEDULE_NOTE` yang dihasilkan dari `format_keep_kloter_schedule_text()`, sehingga tampilan panduan `/pfp` selalu sinkron dengan jadwal aktif.
4. **Pengujian & Dokumentasi**:
   - Memperbarui asersi jadwal di `tests/test_post_keep_and_schedules.py` dan `tests/test_pfp_poster_qa_deep.py` untuk memverifikasi keempat jadwal (`15:00`, `17:59`, `19:00`, `22:05 WIB`), teks panduan Admin/Owner, serta fallback `kloter_label` dari `job.name`.
   - Memperbarui `docs/architecture.md` dan `docs/commands.md`.

## Verifikasi
- `venv/bin/python -m py_compile bot/settings.py bot/jobs.py bot/handlers/pfp.py tests/test_post_keep_and_schedules.py tests/test_pfp_poster_qa_deep.py`
- Eksekusi seluruh test di `tests.test_post_keep_and_schedules` dan `tests.test_pfp_poster_qa_deep` melalui `venv/bin/python`.
