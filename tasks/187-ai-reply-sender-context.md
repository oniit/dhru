# Task 187: Ekstraksi Identitas Pengirim Reply pada `/ai`

## Masalah & Penyebab (Root Cause)
Saat pengguna di grup menanyakan `/ai julian luca siapa`, lalu membalas pesan anggota lain (mis. Iqalla yang mengirim chat singkat/stiker) dengan `/ai dia siapa`, AI tetap menjawab tentang Julian Luca dari giliran obrolan sebelumnya.
Hal ini terjadi karena `_extract_prompt` di `bot/handlers/ai.py` hanya mengambil teks/caption pesan yang dibalas (`reply_to_message.text` / `caption`) tanpa menyertakan identitas pengirimnya (`reply_to_message.from_user`), dan pada pesan media-only tanpa teks/caption konteks reply sama sekali kosong. Selain itu, `_get_cached_directory` mengabaikan `first_name` Telegram bila `profile_json["full_name"]` terisi.

## Solusi
- **`bot/handlers/ai.py`**:
  - Menambahkan `_extract_reply_sender_label(reply_msg, bot_id=...)` yang menyertakan nama tampilan & `@username` pengirim pesan yang dibalas (tanpa `telegram_id`), menandai `[bot]` untuk pesan bot, serta mendukung `sender_chat` dan pesan media-only (`(media/non-teks)`) saat ada pertanyaan.
  - Menambahkan aturan #6 di `_build_system_prompt` agar kata ganti (`dia`, `ini`, `orang ini`) merujuk pada `Pengirim pesan yang dibalas` (bila bukan `[bot]`) dibanding subjek giliran sebelumnya.
  - Menyimpan `_tg_first_name` secara internal di `_get_cached_directory` untuk dicocokkan oleh `_search_directory_single` (`lookup_dhruva_member`) tanpa mengekspos field internal ke output JSON tool.
- **`tests/test_dhru_ai.py`**: Menambahkan `test_reply_sender_identity_and_tg_first_name_lookup`.
- **`docs/architecture.md`**: Memperbarui ringkasan poin 25.

## Verifikasi
- `venv/bin/python -m py_compile bot/handlers/ai.py tests/test_dhru_ai.py`: **exit code 0**.
- Menjalankan seluruh fungsi test `tests/test_dhru_ai.py` via `venv/bin/python` (dengan stub `pytest` & `MonkeyPatch`): lulus.
