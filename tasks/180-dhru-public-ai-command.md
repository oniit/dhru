# Task 180: Penambahan Command Publik `/ai` & `/ai_reset` (Gemini Direct Streaming)

## Latar Belakang
User menginginkan fitur tanya-jawab AI berbasis Gemini API yang ringan untuk langsung dipakai pada bot Dhruva utama melalui perintah `/ai`: terbuka untuk siapa saja di dalam **grup**, sedangkan di **private chat (PM)** dibatasi khusus untuk **Internal, Admin, Owner, dan Shishya** (`ROLE_STUDENT`, `ROLE_BEM`), hemat token, tidak menyebabkan rebutan respon, dan tidak membebani kuota read Turso DB. Sementara itu, konsep bot AI tersendiri untuk tim tepercaya (proyek baru terpisah) disusun dalam dokumen PRD terpisah dan file `ai_bot.py` prototipe sebelumnya dibersihkan dari repositori `dhru`.

## Implementasi Teknis
- **`bot/settings.py`**: Menambahkan pembacaan konfigurasi `.env` opsional untuk `/ai`: `GEMINI_API_KEY`, `GEMINI_MODEL` (default `gemini-3.5-flash-lite`), `GEMINI_THINKING_LEVEL` (opsional `MINIMAL|LOW|MEDIUM|HIGH`), `GEMINI_SYSTEM_PROMPT`, `GEMINI_MAX_TOKENS` (default `1200`), `AI_HISTORY_TURNS` (default `6`), dan `AI_COOLDOWN_SEC` (default `5`). Bot tetap boot normal jika `GEMINI_API_KEY` belum diisi.
- **`bot/handlers/ai.py`**:
  - Menambahkan guard `_is_ai_allowed`: mengizinkan semua pengguna di **grup** (`0` query DB); di **PM** langsung meloloskan `is_admin_elevated` (`0` query DB) dan memvalidasi role `(ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL, ROLE_STUDENT, ROLE_BEM)` untuk pengguna lain via `user_row`.
  - Menyimpan sesi dalam `OrderedDict` LRU berbatas (`MAX_AI_SESSIONS = 500`) per kunci `(chat_id, user_id)` agar obrolan antar user di grup tidak bercampur dan RAM tetap terkontrol.
  - Menggunakan `asyncio.Lock` per `(chat_id, user_id)` dan cooldown anti-spam (`AI_COOLDOWN_SEC`, kecuali Owner) agar tidak ada rebutan respon maupun spam.
  - Memanggil endpoint Gemini REST `streamGenerateContent?alt=sse` via `httpx.AsyncClient` (`1` pertanyaan = `1` request API tanpa overhead tool loop), mendukung konteks *reply* pesan, melakukan *debounced streaming edit* setiap `0.75s`, serta mengkonversi Markdown dasar ke HTML Telegram aman dengan pemecahan pesan di atas 3.800 karakter.
  - Menyediakan `cmd_ai`, `cmd_ai_reset`, dan `close_ai_client()`.
- **`bot/handlers/register.py` & `main.py`**: Mendaftarkan `CommandHandler("ai", ai.cmd_ai)` dan `CommandHandler("ai_reset", ai.cmd_ai_reset)`, serta menutup `httpx.AsyncClient` secara bersih di `post_shutdown`.
- **`bot/handlers/commands.py`**: Menambahkan `/ai` dan `/ai_reset` ke `help_for_role` khusus bagian Shishya (`ROLE_STUDENT`, `ROLE_BEM`) dan Staf/Admin/Owner (`ROLE_OWNER`, `ROLE_ADMIN`, `ROLE_INTERNAL`).
- **`tests/test_dhru_ai.py`**: Pengujian unit offline untuk access control (grup terbuka vs PM whitelist), formatting/chunking, missing key, streaming + reply context + isolasi grup + cooldown + reset, lock guard + LRU eviction, serta visibilitas `/help`.
- **`docs/architecture.md` & `docs/commands.md`**: Diperbarui agar selaras dengan fitur `/ai`.

## Verifikasi
- `python -m py_compile bot/settings.py bot/handlers/ai.py`: **exit code 0**.
- `python -m pytest tests/test_dhru_ai.py tests/test_terminal_bot.py tests/test_public_menu.py tests/test_help_and_export_json.py -v`: **20 passed in 9.41s** (7 test offline `/ai` + 6 test `terminal_bot.py` + 2 test public menu + 5 test help & export).
