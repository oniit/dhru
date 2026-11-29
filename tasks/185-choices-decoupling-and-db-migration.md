# Task 185: Pemisahan Label vs Logika (`choices.yaml`) & Migrasi Paksa Database

## Latar Belakang
User menanyakan dampak penggantian ID mata kuliah `kdo` → `kod` serta penggantian istilah Wakil Rektor menjadi Kepala Biro Akademik & Kepala Biro Umum, lalu menginstruksikan untuk:
1. Mengganti dan memigrasikan ID lama ke versi bersih (`kdo → kod`, `warek1/warek2 → kabiro_akademik/kabiro_umum`, `d_warek1/d_warek2 → d_kabiro_akademik/d_kabiro_umum`, `bem_hara_* → bem_*`) sambil mempertahankan dukungan `legacy_ids`.
2. Mengubah label `d_kabiro_akademik` → **Kepala Biro Akademik** dan `d_kabiro_umum` → **Kepala Biro Umum** (divisi bawahan tetap memakai nama spesifik seperti Dekan, Dosen, SDM, MPPS, dll.), serta menghapus `d_warek3`, `d_pr` (Humas), & `d_pfp` (PFP) dengan migrasi ke database.
3. Membatasi otoritas admin `/pfp` (`/post_keep`, `/pfp post`, `pfp:post`) khusus **Owner & Admin** saja.
4. Membuat arsitektur konfigurasi pilihan agar perubahan label atau alias di masa depan tidak lagi membutuhkan perubahan banyak kode Python maupun memecahkan data DB lama.

## Implementasi Teknis
- **`config/choices.yaml`**:
  - Mengubah `classes` `kdo` → `kod` (*Kimia Organik Dasar*, `legacy_ids: [kdo]`, `aliases: [kdo, kimia organik]`), menambah `is_general: true` pada Kuliah Umum & `is_maba_only: true` pada `ospek_maba`.
  - Mengubah `positions` & `position_details`: `kabiro_akademik` / `d_kabiro_akademik` (`Kepala Biro Akademik`, `legacy_ids: [d_warek1]`), `kabiro_umum` / `d_kabiro_umum` (`Kepala Biro Umum`, `legacy_ids: [d_warek2]`), memindahkan `mpps` (`Kāryāchārya`) ke Biro Umum, menghapus `warek3`/`d_warek3`/`d_pr`/`d_pfp`, serta menyematkan metadata `aliases`, `capabilities`, `charyarthi_open`, dan `hide_in_summary`.
  - Mengubah `bem_positions`: `bem_hara_vistara` → `bem_vistara` (`Vistara`), `bem_hara_nirmana` → `bem_nirmana` (`Nirmana`), `bem_hara_samvada` → `bem_samvada` (`Samvāda`) dengan `legacy_ids` & `aliases`.
- **`bot/settings.py`**:
  - Menambahkan `CHOICES_FINGERPRINT` (`compute_choices_fingerprint`), `find_choice_item`, `canonical_choice_id`, `canonical_choice_ids`, `legacy_id_map`, `choice_ids_with_capability`, `profile_has_capability`, `resolve_highest_position_id`, `is_general_class_item`, dan `is_maba_class_item`.
  - Mengubah `get_charyarthi_divisions()` agar membaca flag `charyarthi_open` dari YAML, serta `resolve_division_id()` agar membaca penuh `id`, prefix, `legacy_ids`, `aliases`, dan label (dengan *diacritic folding*) tanpa `alias_map` hardcoded.
  - Memperbarui `choice_label` dan `multi_choice_labels` agar mendukung fallback `legacy_ids` sekaligus deduplikasi kanonik.
- **`bot/handlers/common.py`, `commands.py`, `attendance.py`, `tugas.py`, `pfp.py`, `ai.py`, `kic_card.py`, `kts_card.py`**:
  - Mengganti pengecekan hardcoded jabatan (`d_dekan`, `d_dosen`, `d_guru_besar`, `d_coach`, `d_pembina`, `d_sekre`, `d_umum_sdm`) dengan `profile_has_capability`, menyatukan penentuan Padavi lewat `resolve_highest_position_id`, dan menyederhanakan `_class_label` agar memakai `find_choice_item` + `choice_label`.
  - Membatasi `is_authorized_pfp_admin` di `bot/handlers/pfp.py` serta tampilan `help_for_role` di `bot/handlers/commands.py` khusus Owner & Admin.
  - Menyertakan `CHOICES_FINGERPRINT` di cache key `kic_card.py`, `kts_card.py`, dan `_choices_summary_cache` di `bot/handlers/ai.py`.
- **`bot/database.py`**:
  - Menambahkan `normalize_profile_choice_fields` dan `Database.ensure_choices_migrated()` yang dijalankan otomatis di `Database.connect()` saat flag `bot_settings.choices_migration_2026_v1` belum `'done'` (1 PK lookup di startup berikutnya agar hemat read Turso).
  - Migrasi memperbarui `users.profile_json`, `profile_change_requests.proposed_json`, `attendance_sessions.class_id`, `task_assignments.class_id`, `charyarthi_questions`, `charyarthi_answers`, dan `warkat_codes` (`kdo → kod`, `warek1/2 → kabiro_*`, `bem_hara_* → bem_*`, melepas `d_warek3`/`d_pr`/`d_pfp` serta menyinkronkan `position`).
- **`tests/` & `docs/`**:
  - Memperbarui `tests/test_charyarthi.py`, `tests/test_post_keep_and_schedules.py`, `tests/test_pfp_poster_qa_deep.py`, menambah `tests/test_choices_architecture_and_migration.py`, serta menyinkronkan `docs/architecture.md`, `docs/commands.md`, dan `docs/database.md`.

## Verifikasi
- `python -m py_compile bot/settings.py bot/database.py bot/kic_card.py bot/kts_card.py bot/handlers/common.py bot/handlers/commands.py bot/handlers/attendance.py bot/handlers/tugas.py bot/handlers/pfp.py bot/handlers/ai.py main.py`: **exit code 0**.
- `python -m pytest tests/test_choices_architecture_and_migration.py tests/test_dhru_ai.py tests/test_post_keep_and_schedules.py tests/test_pfp_poster_qa_deep.py tests/test_pfp_akun_kerja.py tests/test_pfp_qa.py tests/test_pfp.py tests/test_dosen.py tests/test_tujuh_pusaka.py tests/test_bot_groups.py tests/test_startup_notify.py tests/test_terminal_bot.py tests/test_public_menu.py tests/test_help_and_export_json.py -v`: **129 passed in 68.95s** (offline, SQLite in-memory & mock).
- `python -m pytest tests/test_charyarthi.py -k test_charyarthi_hierarchy_and_display -v`: **1 passed, 9 deselected in 8.06s**.
- Eksekusi langsung `db.ensure_choices_migrated(conn, force=True)` pada Turso `.env` (`bot-dev-oniit.aws-us-east-1.turso.io`): **exit code 0**, `flag= done`, `stats= {'users_updated': 0, 'requests_updated': 0, 'attendance_sessions_updated': 0, 'task_assignments_updated': 0, 'charyarthi_questions_updated': 0, 'charyarthi_answers_updated': 0, 'warkat_codes_updated': 0}` (database dev bersih; database production VPS otomatis bermigrasi saat startup/reload berikutnya).
