# Task 183: Pengetahuan Dunia Dhruva & Read-Only DB Tools pada `/ai`

## Latar Belakang
User menginginkan asisten `/ai` memahami konteks organisasi/akademi Dhruva (non-teknis, dilarang membahas hal teknis bot/kode/server) melalui file pengetahuan yang mudah diisi (`config/dhruva_knowledge.md`), serta dapat menjawab pertanyaan interaktif terkait data warga Dhruva (seperti *"siapa yang paling rajin masuk kelas?"*, *"agra urutan 9 dan 10 siapa?"*, *"charya {nama} staf apa ya?"*, dan profil diri) tanpa membocorkan data sensitif maupun membebani kuota read Turso DB.

## Implementasi Teknis
- **`config/dhruva_knowledge.md`**: Template pengetahuan Dhruva yang siap diisi user (identitas & sejarah, nilai/budaya, peran/divisi non-teknis, Agra/akademik, FAQ, dan gaya bicara AI). Bagian komentar HTML (`<!-- ... -->`) dan judul kosong otomatis diabaikan agar tidak memboroskan token.
- **`bot/handlers/ai.py`**:
  - **`_load_dhruva_knowledge` & `_build_choices_summary`**: Memuat `config/dhruva_knowledge.md` (batas 6.000 karakter, dengan `mtime` cache) bersama ringkasan ringkas fakultas, jurusan, matkul, UKM, kelompok Pravesi, jabatan Chārya/Nayaka (tanpa aksara Devanagari untuk menghemat token), dan BEM dari `config/choices.yaml` ke dalam `systemInstruction`.
  - **6 Read-Only Cached DB Tools (Gemini Function Calling)**:
    - `get_agra_leaderboard` (`agra_ledger` + `users`, cache TTL 10 menit, payload ringkas peringkat/nama/muse/peran/total_agra).
    - `get_attendance_leaderboard` (`attendance_records` + `attendance_sessions`, cache TTL 10 menit, payload ringkas hadir/izin, mendukung kategori `kelas`, `ukm`, `charya`, `pravesi`, `semua`).
    - `lookup_dhruva_member` (pencarian fleksibel normalisasi diakritik & token pada `nama`, `muse`, `username`, `jabatan`, `fakultas`, `jurusan`, `ukm` dari cache direktori 10 menit, maks 8 hasil).
    - `get_dhruva_stats` (agregasi jumlah warga per peran, fakultas, jurusan dari cache direktori).
    - `get_my_dhruva_profile` (profil aman milik penanya sendiri, cache TTL 3 menit).
    - `get_open_activities` (presensi dan tugas yang sedang dibuka, mengecualikan `staff_auto`, cache TTL 1 menit).
  - **Efisiensi Token Gemini (`bot/settings.py` & `bot/handlers/ai.py`)**: Default `GEMINI_MODEL=gemini-3.5-flash-lite`, `GEMINI_THINKING_LEVEL=MINIMAL`, `GEMINI_MAX_TOKENS=800`, `AI_HISTORY_TURNS=4`, `AI_COOLDOWN_SEC=10`, ringkasan deskripsi tool, serta pembatasan teks riwayat tersimpan per turn (`500`/`700` karakter).
  - **Privasi & Keamanan**: Menutup akses field/tabel sensitif (`birth_date`, `menfess`, `manosraya`, kode akses, dan `telegram_id`), menggunakan `_row_val` aman untuk semua tipe row DB.
  - **Kompatibilitas Gemini 3.5/3.6 Function Calling**: `_stream_gemini_sse` mendukung hingga 4 putaran tool call dan meneruskan ulang `parts` model (termasuk `thought_signature` / `thoughtSignature`) secara persis.
- **`tests/test_dhru_ai.py`**: Menambahkan pengujian loading `dhruva_knowledge.md`, semua DB tool di SQLite in-memory (termasuk uji peringkat 9–10, kehadiran kelas vs UKM/staf, pencarian `charya budi`, filter privasi, cache hit 0-query), serta round-trip `thoughtSignature`.
- **`docs/architecture.md` & `docs/commands.md`**: Memperbarui dokumentasi `/ai`.

## Verifikasi
- Pengukuran ukuran payload prompt & tool (`ai._build_system_prompt('group')` + `ai._TOOL_DECLARATIONS` saat `config/dhruva_knowledge.md` masih kosong): turun dari **4.768 karakter** (`sys_prompt_chars=2338`, `tools_chars=2430`) menjadi **3.075 karakter** (`sys_prompt_chars=1493`, `tools_chars=1582`).
- `python -m py_compile bot/settings.py bot/handlers/ai.py main.py`: **exit code 0**.
- `python -m pytest tests/test_dhru_ai.py tests/test_bot_groups.py tests/test_startup_notify.py tests/test_terminal_bot.py tests/test_public_menu.py tests/test_help_and_export_json.py -v`: **39 passed in 17.04s** (10 test offline `/ai` termasuk DB tools SQLite in-memory, cache hit 0-query, `thinkingConfig`, & `thoughtSignature` round-trip + 29 test regresi lainnya; live Gemini API tidak dipanggil).
