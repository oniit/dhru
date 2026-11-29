# Task 186: Verifikasi Owner di System Prompt `/ai`, Gaya Bahasa Indo Klasik, & Penegasan Penolakan Mutasi Agra

## Latar Belakang
User menginstruksikan untuk:
1. Menerapkan verifikasi `OWNER_ID` di `systemInstruction` `/ai` agar hanya penanya terverifikasi sebagai Adhipati Dika (Pemilik) yang bebas meminta topik/kreativitas apa pun, sedangkan non-owner tidak dapat melakukan *identity spoofing*.
2. Mempertegas aturan penolakan permintaan mutasi Agra/data kampus pada aturan prompt poin 4 (melengkapi 6 DB tool *read-only*).
3. Mengatur gaya bahasa balasan `/ai` ke Bahasa Indonesia klasik-akademik era Hindia-Belanda (EYD modern, tanpa ejaan `oe`/`dj`, lugas & tidak lebay).

## Implementasi Teknis
- **`bot/handlers/ai.py`**:
  - Memperbarui `_build_system_prompt(chat_type, *, uid=None)` dan pemanggilannya di `cmd_ai(..., uid=uid)` untuk membedakan aturan 1 & 5 berdasarkan `settings.is_owner(uid)`.
  - Mempertegas aturan 4 agar menolak permintaan mengubah Agra, nilai, presensi, atau data kampus.
- **`bot/settings.py`**: Memperbarui default `GEMINI_SYSTEM_PROMPT` agar mengarahkan gaya Bahasa Indonesia klasik-akademik yang sopan, berwibawa, ringkas, dan tidak berlebihan.
- **`config/dhruva_knowledge.md`**: Menyelaraskan bagian 6 ke gaya Bahasa Indonesia klasik-akademik sambil tetap menjaga panjang bersih di bawah batas `6.000` karakter (`5.963` karakter).
- **`tests/test_dhru_ai.py`** & **`docs/architecture.md`**: Menambahkan `test_system_prompt_owner_verification_classic_style_and_agra_guard` serta memperbarui poin 25 di `docs/architecture.md`.

## Verifikasi
- `ai._load_dhruva_knowledge()`: **5.963 karakter** (`sys_prompt_chars=7857` untuk non-owner grup).
- `python -m py_compile bot/settings.py bot/handlers/ai.py`: **exit code 0**.
- `python -m pytest tests/test_dhru_ai.py tests/test_choices_architecture_and_migration.py tests/test_bot_groups.py tests/test_startup_notify.py tests/test_terminal_bot.py tests/test_public_menu.py tests/test_help_and_export_json.py -v`: **43 passed in 13.60s** (offline, mock & SQLite in-memory; live Gemini API tidak dipanggil).
