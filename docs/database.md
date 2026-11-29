# Database Schema & Data Dictionary

Sistem menggunakan **Turso** (remote database via `libsql_client`) secara eksklusif untuk lingkungan produksi (*production*) maupun pengujian/pengembangan (*developing/testing*). Database SQLite lokal (`data/bot.db`) tidak digunakan dan telah dihapus.

Inisialisasi skema dilakukan melalui string `SCHEMA` dan migrasi otomatis pada method `connect()` di [`bot/database.py`](file:///c:/Users/onit/OneDrive/Documents/Python/tele/dhru/bot/database.py).

### Ketahanan Koneksi Turso (Connection Resilience & Auto-Retry)
Karena Turso berjalan melalui HTTP API over internet, koneksi idle TCP keep-alive yang disimpan di pool `aiohttp` rentan diputus oleh edge proxy (Cloudflare/Turso) saat bot tidak melakukan query selama beberapa saat. Kelas `AiosqliteConnectionMock` mengimplementasikan:
- **Deteksi Transient Error**: Mengenali error jaringan seperti `aiohttp.ClientError`, `ServerDisconnectedError`, `ClientOSError`, dan timeout.
- **Auto-Retry Cerdas**: Melakukan retry hingga 3 kali dengan backoff bertahap (`0.3s * attempt`).
- **Client Re-initialization**: Jika retry pertama masih gagal, koneksi client `libsql_client` akan di-close dan dibuat ulang secara transparan menggunakan URL dan authToken yang tersimpan.
- **Penanganan Constraint Integrity**: Pada Turso over HTTP (`libsql_client`), pelanggaran `UNIQUE` constraint menimbulkan `KeyError: 'result'` alih-alih `aiosqlite.IntegrityError` standar. Helper `_is_integrity_error(e)` digunakan di layer database untuk menangani kompatibilitas silang antara driver lokal SQLite dan remote Turso secara konsisten.

### Efisiensi Pembacaan & Optimasi Index (Read Optimization)
Turso memberlakukan kuota berbasis jumlah baris yang dibaca (*rows read*). Tanpa index, kueri filter (seperti pencarian status pending atau pencarian username) memicu *Full Table Scan*, yang dapat menghabiskan kuota ratusan juta pembacaan jika di-poll secara rutin.
Seluruh tabel antrean, relasi, dan kolom yang sering difilter kini dilengkapi index terdedikasi:
- `idx_users_username_lower`: Index fungsional `lower(username)` pada tabel `users`.
- `idx_users_role`: Index kolom `users(role)` untuk filtering kilat mahasiswa aktif saat tutup generasi / kelulusan massal tanpa *full table scan*.
- `idx_users_student_id`: Index fungsional `json_extract(profile_json, '$.student_id')` pada `users` untuk lookup cepat mahasiswa berdasarkan NIM tanpa full table scan.
- `idx_group_seen_username_lower`: Index fungsional `lower(username)` pada `group_seen_users`.
- `idx_group_seen_chat_bot`: Index komposit `(chat_id, is_bot, last_seen_at)`.
- `idx_promo_status`, `idx_promo_link`, `idx_promo_user_status`: Index pada tabel `promo_verifications`.
- `idx_userbot_requests_status`: Index pada `userbot_requests(status)` untuk mempercepat IPC polling tanpa membaca baris tabel secara penuh.
- `idx_broadcast_jobs_status`: Index pada `broadcast_jobs(status, id)`.
- `idx_attendance_sessions_class_closed`, `idx_attendance_sessions_closed_opened`, `idx_attendance_sessions_opened_by`: Index status sesi presensi.
- `idx_attendance_records_user`: Index pada `attendance_records(telegram_id)`.
- `idx_task_open`: Index pada `task_assignments(is_open, created_at)`.
- `idx_game_sessions_active`: Index pada `game_sessions(chat_id, is_active)`.
- `idx_audit_log_actor`: Index pada `audit_log(actor_id)`.
- `idx_linked_accounts_promo`: Index pada `linked_accounts(promo_user_id)`.
- `idx_bot_chats_active_type`: Index pada `bot_chats(is_active, type)`.
- `idx_charyarthi_q_div_order`: Index pada `charyarthi_questions(division_id, question_order)`.
- `idx_agra_actor`: Index pada `agra_ledger(actor_telegram_id)`.
- `idx_users_created_at`: Index pada `users(created_at)` untuk sorting kronologis cepat user terdaftar.
- `idx_pcr_telegram_id`: Index pada `profile_change_requests(telegram_id)` untuk lookup riwayat permohonan profil.
- `idx_pfp_logs_created_at`: Index pada `pfp_logs(created_at)` untuk filtering cepat rekap harian & mingguan tanpa *full table scan*.
- `idx_pfp_logs_user_date`: Index komposit `pfp_logs(user_id, created_at)` untuk aggregasi cepat per user.
- `idx_warkat_used_by`: Index pada `warkat_codes(used_by)` untuk lookup cepat ketersediaan warkat yang belum digunakan.
- `idx_warkat_created_at`: Index pada `warkat_codes(created_at)` untuk sorting kronologis daftar warkat.
- `idx_task_sub_student`: Index pada `task_submissions(student_telegram_id)` untuk lookup pengumpulan tugas mahasiswa.

Selain index, worker background (seperti `checker.py`) menggunakan *adaptive polling*: jika antrean kosong (*idle*), interval sleep dinaikkan menjadi 3.5 detik; jika ada antrean yang diproses, interval turun ke 1 detik agar proses berlangsung cepat.

---

## Tabel Utama & Struktur Data

### 1. `users`
Menyimpan data akun utama dan profil JSON *schema-less*.
- `telegram_id` (INTEGER PRIMARY KEY): ID pengguna Telegram
- `username`, `first_name`, `last_name` (TEXT): Informasi profil Telegram
- `language_code` (TEXT), `is_premium` (INTEGER), `is_bot` (INTEGER)
- `role` (TEXT NOT NULL DEFAULT 'public'): Peran pengguna (`owner`, `admin`, `internal`, `bem`, `student`, `maba`, `charyarthi`, `public`)
- `profile_json` (TEXT NOT NULL DEFAULT '{}'): JSON menyimpan data formulir (NIM, fakultas, jurusan, dll). Khusus staf internal/admin/owner, juga menyimpan metadata kontrak:
  - `contract_seq_no` (int): ID unik/nomor urut tetap staf.
  - `internal_since` (str): Tanggal pertama kali resmi mengesahkan kontrak kerja internal.
  - `contract_count` (int): Counter termin/perpanjangan kontrak (1, 2, dst).
  - `contract_start`, `contract_end`, `contract_end_ts`: Rentang masa aktif kontrak berjalan.
  - `contract_history` (list[dict]): Rekam jejak teks riwayat penandatanganan kontrak (`iteration`, `period`, `nomor_surat`, `signed_at`).
  - `ttd_file_id` (str): Telegram photo file ID spesimen tanda tangan digital.
- `raw_profile_json` (TEXT), `onboarding_step` (TEXT): State onboarding per-user
- `created_at` (REAL), `updated_at` (REAL): Timestamp pembuatan/pembaruan
- **Konsistensi Username**: Setiap pembaruan `username` non-kosong (`upsert_user_from_telegram`, `sync_user_basic_info`, `migrate_user_data`) otomatis mengosongkan (`NULL`) `username` usang pada baris `telegram_id` lain melalui index `idx_users_username_lower`. Lookup (`find_ids_by_usernames`, `get_user_by_username_or_id`) membatasi hasil 1 ID per `@username` dan melakukan disambiguasi IPC `RESOLVE:` jika terjadi konflik historis.

### 2. `profile_change_requests` & `profile_request_mod_messages`
Menampung pengajuan perubahan profil sensitif oleh user yang memerlukan persetujuan admin/owner.
- `id` (INTEGER PRIMARY KEY AUTOINCREMENT)
- `telegram_id` (INTEGER NOT NULL): ID Pemohon
- `proposed_json` (TEXT NOT NULL): Perubahan yang diajukan
- `status` (TEXT NOT NULL DEFAULT 'pending'): Status (`pending`, `accepted`, `rejected`)
- `created_at` (REAL), `decided_at` (REAL), `decided_by` (INTEGER)
- `moderator_prompt_text` (TEXT)

### 3. `agra_ledger`
Riwayat mutasi poin Agra (ledger-based). Saldo dihitung dinamis via `SUM(amount)`.
- `id` (INTEGER PRIMARY KEY AUTOINCREMENT)
- `target_telegram_id` (INTEGER NOT NULL): ID Penerima/Pemilik Agra
- `actor_telegram_id` (INTEGER NOT NULL): ID Pelaku mutasi (Bot/User/Admin)
- `amount` (INTEGER NOT NULL): Jumlah mutasi (positif = penambahan, negatif = pemotongan)
- `description` (TEXT NOT NULL): Alasan/keterangan mutasi
- `chat_id` (INTEGER), `message_id` (INTEGER): Konteks pesan/grup
- `created_at` (REAL NOT NULL)
- **Note**: Pemotongan saldo dilakukan secara atomik (*INSERT INTO ... SELECT ... WHERE*) untuk mencegah *race condition* (TOCTOU).

### 4. `attendance_sessions` & `attendance_records`
Manajemen sesi presensi dan entri kehadiran pengguna.
- `attendance_sessions`: `id`, `class_id`, `title`, `opened_by`, `chat_id`, `opened_at`, `closed_at`, `announce_message_id`, `extra_data`
- `attendance_records`: `id`, `session_id`, `telegram_id`, `recorded_at`, `status` (default: 'hadir')
- **Constraint**: `UNIQUE(session_id, telegram_id)` mencegah presensi ganda.

### 5. `audit_log`
Catatan aktivitas dan audit internal sistem.
- `id` (INTEGER PRIMARY KEY AUTOINCREMENT)
- `actor_id` (INTEGER): ID Pelaku aksi
- `action` (TEXT NOT NULL): Jenis tindakan
- `detail` (TEXT): Detail keterangan
- `created_at` (REAL NOT NULL)

### 6. `access_codes`
Kode akses pendaftaran/elevasi peran.
- `code` (TEXT PRIMARY KEY)
- `created_at` (REAL NOT NULL), `used_by` (INTEGER), `used_at` (REAL)
- `target_role` (TEXT NOT NULL DEFAULT 'student')

### 7. `triggers`
Keyword triggers otomatis untuk merespons pesan tertentu di obrolan/grup.
- `id` (INTEGER PRIMARY KEY AUTOINCREMENT)
- `keyword` (TEXT NOT NULL), `actions_json` (TEXT NOT NULL), `created_by` (INTEGER NOT NULL)
- **Index**: `CREATE UNIQUE INDEX IF NOT EXISTS idx_triggers_keyword ON triggers(keyword)` (mencegah keyword duplikat).

### 8. `bot_chats`
Daftar grup tempat bot terpasang.
- `chat_id` (INTEGER PRIMARY KEY), `type` (TEXT), `title` (TEXT), `is_active` (INTEGER DEFAULT 1)
- `greeting_message` (TEXT): Pesan sambutan member baru
- `updated_at` (REAL)

### 9. `task_assignments` & `task_submissions`
Manajemen penugasan dan pengumpulan jawaban tugas.
- `task_assignments`: `id`, `class_id`, `title`, `created_by`, `created_at`, `is_open`
- `task_submissions`: `id`, `task_id`, `student_id`, `content`, `status`, `reject_reason`, `channel_message_id`, `reviewed_by`, `submitted_at`, `reviewed_at`
- **Constraint**: `UNIQUE(task_id, student_id)` mencegah submit ganda.

### 10. `group_seen_users`
Pelacakan anggota grup yang pernah terlihat oleh bot.
- `chat_id` (INTEGER NOT NULL), `telegram_id` (INTEGER NOT NULL), `username` (TEXT), `first_name` (TEXT), `last_name` (TEXT), `is_bot` (INTEGER), `last_seen_at` (REAL)
- `PRIMARY KEY (chat_id, telegram_id)`
- Pembaruan `touch_group_seen_user` turut mengosongkan `username` usang milik `telegram_id` lain melalui `idx_group_seen_username_lower`, dan lookup oleh `resolve_target_user` / `cmd_kick` mengurutkan `last_seen_at DESC` serta mendisambiguasi konflik via IPC.

### 11. `game_settings`, `game_sessions`, & `group_game_permissions`
Manajemen mini-game obrolan (Kata Rahasia, Tahan Dulu, dll).
- `game_settings`: `id`, `game_name`, `setting_name`, `data_json`
- `game_sessions`: `id`, `chat_id`, `game_name`, `setting_name`, `is_active`, `state_json`, `created_at`, `updated_at`
- `group_game_permissions`: `chat_id`, `game_name`, `is_allowed` (1/0)

### 12. `menfess_history`
Riwayat pengiriman pesan rahasia (menfess) dan Agra gift.
- `id` (INTEGER PRIMARY KEY AUTOINCREMENT)
- `sender_id` (INTEGER NOT NULL), `receiver_id` (INTEGER NOT NULL)
- `message_text` (TEXT NOT NULL), `gift_agra` (INTEGER DEFAULT 0)
- `created_at` (REAL NOT NULL)

### 13. `promo_verifications` & `linked_accounts`
Verifikasi promosi (LPM / Story) dan relasi Akun Kerja (digunakan pada `/lpm`, `/story`, serta `/pfp`).
- `promo_verifications`: `id`, `user_id`, `link`, `status`, `promo_type`, `created_at`
- `linked_accounts`: `main_user_id`, `promo_user_id`, `created_at`
  - Lookup balik `get_main_account_by_linked` menggunakan index `idx_linked_accounts_promo` dengan pengurutan deterministik (`ORDER BY created_at ASC, main_user_id ASC LIMIT 1`).
  - Penautan baru memvalidasi relasi 1-ke-N (1 Akun Kerja maksimal 1 Akun Utama, anti-rantai/siklus) dan mendukung pemutusan tautan lewat `remove_linked_account`.

### 14. `bot_settings`
Konfigurasi dinamis bot (*key-value*).
- `setting_key` (TEXT PRIMARY KEY), `setting_value` (TEXT NOT NULL)
- Digunakan untuk: `promo_lpm_keyword`, `promo_story_post`, `ospek_mode`, `contract_last_seq` (atomic counter penomoran surat kontrak), dan `choices_migration_2026_v1` (penanda 1-PK-lookup bahwa migrasi ID pilihan lama ke ID kanonik telah selesai dijalankan).

### 15. `userbot_requests`
Komunikasi antarmuka (IPC) antara `main.py` dan `checker.py` (Pyrogram userbot), termasuk aksi `GET_MEMBERS`, `RESOLVE`, `FORWARD`, dan `KEEP_TO_POST`.
- `id` (INTEGER PRIMARY KEY AUTOINCREMENT), `chat_id` (TEXT NOT NULL), `action` (TEXT NOT NULL), `status` (TEXT NOT NULL DEFAULT 'PENDING' -> 'PROCESSING' -> 'DONE'/'ERROR'), `result` (TEXT), `created_at` (REAL), `updated_at` (REAL)
- *Index:* `idx_userbot_requests_status` ON `userbot_requests(status)`. Pembuatan permintaan (`create_userbot_request`) langsung mengeksekusi `commit()`, dan pekerja `checker.py` melakukan klaim atomik `PENDING -> PROCESSING`.

### 16. `user_chat_stats`
Statistik aktivitas pesan pengguna di grup.
- `user_id` (INTEGER NOT NULL), `chat_id` (INTEGER NOT NULL), `message_count` (INTEGER NOT NULL DEFAULT 0), `last_active_at` (REAL NOT NULL)
- `PRIMARY KEY (user_id, chat_id)`

### 17. `broadcast_jobs`
Antrean tugas pengiriman pesan massal (/broadcast).
- `id` (INTEGER PRIMARY KEY AUTOINCREMENT)
- `message_text` (TEXT NOT NULL): Isi pesan broadcast
- `target_users_json` (TEXT NOT NULL): JSON array target Telegram ID
- `processed_users_json` (TEXT NOT NULL DEFAULT '[]'): Target yang telah diproses
- `reporter_id` (INTEGER): Telegram ID pemohon broadcast
- `status` (TEXT DEFAULT 'pending'): Status pekerjaan (`pending`, `completed`, `failed`)

### 18. `manosraya_history`
Riwayat pengiriman aspirasi (Yaksa Open Arms).
- `id` (INTEGER PRIMARY KEY AUTOINCREMENT)
- `sender_id` (INTEGER NOT NULL): Pengirim pesan
- `message_text` (TEXT NOT NULL): Isi pesan
- `created_at` (REAL NOT NULL)

### 19. `charyarthi_questions`
Daftar pertanyaan tes esai/studi kasus spesifik per divisi untuk pendaftaran calon staf Chāryārthī.
- `id` (INTEGER PRIMARY KEY AUTOINCREMENT)
- `division_id` (TEXT NOT NULL): ID divisi yang dilamar (contoh: `d_editor`, `d_hrd`)
- `question_order` (INTEGER NOT NULL): Urutan nomor soal (1, 2, 3...)
- `question_text` (TEXT NOT NULL): Teks pertanyaan esai
- `created_at` (REAL NOT NULL): Timestamp pembuatan

### 20. `charyarthi_answers`
Draft dan jawaban tes esai divisi yang dikerjakan oleh pelamar calon staf.
- `id` (INTEGER PRIMARY KEY AUTOINCREMENT)
- `telegram_id` (INTEGER NOT NULL): ID Telegram pelamar
- `division_id` (TEXT NOT NULL): ID divisi yang dilamar
- `question_id` (INTEGER NOT NULL): ID pertanyaan pada tabel `charyarthi_questions`
- `answer_text` (TEXT NOT NULL): Teks jawaban pelamar
- `updated_at` (REAL NOT NULL): Timestamp update terakhir
- `UNIQUE (telegram_id, division_id, question_id)`

### 21. `graduation_records`
Tabel cermin (*mirroring*) cloud remote untuk data kelulusan, nilai mata kuliah, IPK, dan predikat shishya lintas generasi.
- `nim` (TEXT PRIMARY KEY): Nomor Induk Mahasiswa resmi
- `nama` (TEXT NOT NULL): Nama lengkap wisudawan
- `generasi` (TEXT NOT NULL): Angkatan/generasi wisudawan (contoh: `"1"`, `"2"`)
- `data_json` (TEXT NOT NULL): Serialisasi lengkap riwayat akademik (matkul, sks, nilai, ukm, ikk, predikat)
- `created_at` (REAL NOT NULL): Timestamp pembuatan arsip
- `updated_at` (REAL NOT NULL): Timestamp pembaruan arsip
- *Indexes:* `idx_grad_records_nama` ON `nama`, `idx_grad_records_gen` ON `generasi`

### 22. `pfp_logs`
Tabel pencatatan riwayat eksekusi forward channel post (`/pfp`) yang berhasil diforward ke `KEEP_CH_ID`.
- `id` (INTEGER PRIMARY KEY AUTOINCREMENT)
- `user_id` (INTEGER NOT NULL): ID Telegram pemilik kredit perintah (Akun Utama bila dieksekusi oleh Akun Kerja yang tertaut; pelacakan aktor eksekusi tercatat pada `agra_ledger.actor_telegram_id`)
- `chat_id` (INTEGER NOT NULL): ID chat/grup tempat perintah dikirim
- `channel_id` (TEXT NOT NULL): Username atau ID channel sumber
- `first_msg_id` (INTEGER NOT NULL): ID postingan awal yang diforward
- `last_msg_id` (INTEGER NOT NULL): ID postingan akhir yang diforward
- `forwarded_count` (INTEGER NOT NULL): Jumlah total postingan yang berhasil diforward
- `created_at` (REAL NOT NULL): Timestamp eksekusi perintah (epoch seconds)
- *Indexes:* `idx_pfp_logs_created_at` ON `pfp_logs(created_at)`, `idx_pfp_logs_user_date` ON `pfp_logs(user_id, created_at)`
- Saat migrasi akun (`/pindah_data` / `migrate_user_data`), kolom `pfp_logs.user_id` turut dimigrasikan ke `new_id`.

### 23. `warkat_codes`
Tabel penyimpanan voucher/kode akses khusus Warkat Kehormatan untuk alumni/purnata terpilih.
- `code` (TEXT PRIMARY KEY): Kode unik warkat (format `WARKAT-XXX-YYY`)
- `created_at` (REAL NOT NULL): Timestamp pembuatan warkat (epoch seconds)
- `created_by` (INTEGER NOT NULL): ID Telegram owner yang membuat warkat
- `expires_charya` (REAL NOT NULL): Batas waktu masa berlaku untuk Jalur Khusus Charya (60 hari dari pembuatan)
- `created_gen` (INTEGER NOT NULL DEFAULT 1): Nomor generasi saat warkat dibuat
- `max_generasi` (INTEGER NOT NULL): Batas generasi maksimum untuk Jalur Bebas Pravesa (`created_gen + 2`)
- `used_by` (INTEGER): ID Telegram pengguna yang menukarkan warkat (NULL jika belum dipakai)
- `used_at` (REAL): Timestamp penukaran warkat
- `chosen_track` (TEXT): Jalur yang dipilih (`charya` atau `pravesa`)
- `charya_div_1` (TEXT): Divisi pilihan 1 jika memilih jalur Charya
- `charya_div_2` (TEXT): Divisi pilihan 2 jika memilih jalur Charya
- `charya_div_3` (TEXT): Divisi pilihan 3 jika memilih jalur Charya
- *Indexes:* `idx_warkat_used_by` ON `warkat_codes(used_by)`, `idx_warkat_created_at` ON `warkat_codes(created_at)`

---

## Konfigurasi Database Turso

Bot ini berjalan eksklusif menggunakan Turso via `libsql_client`. Environment variable berikut wajib tersedia di `.env`:
```env
TURSO_DB_URL=libsql://<your-database>.turso.io
TURSO_AUTH_TOKEN=<your-turso-auth-token>
```
Tidak ada database SQLite lokal yang digunakan untuk testing atau produksi. Seluruh pengujian otomatis dan pengembangan menggunakan credentials Turso pengembangan dari `.env`.