# Task 184: Kurasi `dhruva_knowledge.md`, Fix `KNOWLEDGE_PATH`, & Sinkronisasi `Kimia Organik Dasar`

## Latar Belakang
User menyerahkan 11 screenshot informasi Dhruva serta file mentah `dhruva.txt` (gabungan 3 sesi pengarahan) untuk dirangkum ke `config/dhruva_knowledge.md`, sekaligus menyelesaikan perbedaan informasi antar sumber dan memperbaiki penamaan mata kuliah Kimia di `config/choices.yaml`.

## Implementasi Teknis
- **`config/dhruva_knowledge.md`**: Merangkum seluruh informasi resmi terkurasi sesuai pilihan user (total bersih **5.978 karakter** dari batas `6.000` karakter agar terbaca penuh):
  1. Identitas, sejarah Hindia-Belanda/Sansekerta, visi, misi, filosofi & palet warna logo.
  2. Struktur pimpinan & staf aktif (2 Biro: Akademik/Āchārya & Umum/Pāchārya; MPPS `Kāryāchārya` masuk Biro Umum; tanpa Biro Eksternal, Humas, maupun PFP), warga (*Shishya*, *Pravesi*, *Chāryārthī*, *Pūrnata*), PDN, dan 4 divisi BEM Yakṣa (`Pradhana`, `Vistara`, `Nirmana`, `Samvāda` tanpa awalan *Hara*), tanpa daftar nama pejabat statis.
  3. Sistem akademik: matkul wajib 2x/minggu @ 50 menit (`Kimia Organik Dasar`), Kuliah Umum 1x/minggu 60–75 menit, jadwal KBM Selasa–Jumat 19.00–21.00 WIB, presensi `-10` menit awal s.d. `-10` menit akhir, bobot nilai `10/30/20/40%`, kalender Minggu `0–8`.
  4. Tata tertib PDN, izin maks. 3 hari, cuti maks. 7 hari, SP (`3x/5x/7x`), poin *Agra*, serta 7 Besar *7 Sevapati* & *7 Vidyapati*.
  5. Pekan Yatra (`@DhruvaKonten`), sarana prasarana (*Sabhāgṛha* s.d. *Titip Bisik*), tagar, kanal resmi, dan narahubung resmi (`@dhruvaekagrabot`, `@dhruvamitrabot`, `@HRDhruvabot`, `@acadhruvabot`).
- **`config/choices.yaml`**: Memperbarui label `id: kdo` dari `Kimia Dasar Organik` menjadi `Kimia Organik Dasar`.
- **`bot/handlers/ai.py`**: Memperbaiki bug `ROOT_DIR` yang sebelumnya memakai `Path(__file__).resolve().parent.parent` (mengarah ke `bot/`, sehingga `KNOWLEDGE_PATH` menghasilkan 0 karakter) menjadi `settings.ROOT`.
- **`tests/test_dhru_ai.py`**: Menambahkan asersi pada `test_load_dhruva_knowledge_and_system_prompt` agar memastikan `ai.KNOWLEDGE_PATH == settings.ROOT / "config" / "dhruva_knowledge.md"`, file terbaca non-kosong, tidak terpotong (`< 6000` karakter), dan `Kimia Organik Dasar` muncul di `_build_system_prompt("group")`.

## Verifikasi
- `ai._load_dhruva_knowledge()`: **5.978 karakter**, `ends_clean=True`, `sys_prompt_chars=7598`.
- `python -m py_compile bot/handlers/ai.py bot/settings.py main.py`: **exit code 0**.
- `python -m pytest tests/test_dhru_ai.py tests/test_bot_groups.py tests/test_startup_notify.py tests/test_terminal_bot.py tests/test_public_menu.py tests/test_help_and_export_json.py -v`: **39 passed in 5.03s** (offline, mock & SQLite in-memory; live Gemini API tidak dipanggil).
- `python -m pytest tests/test_charyarthi.py -k test_charyarthi_hierarchy_and_display -v`: **1 passed, 9 deselected in 3.95s** (9 tes DB pada `test_charyarthi.py` butuh koneksi network ke Turso sehingga gagal DNS di sandbox offline).
