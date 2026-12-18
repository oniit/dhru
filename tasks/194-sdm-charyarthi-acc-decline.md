# Task 194: Izin Tim SDM untuk ACC & Decline Pendaftar Chāryārthī

## Ringkasan Perubahan
Memberikan izin kepada staf aktif Pengembangan SDM (`capability: sdm`, yaitu `d_hrd` / legacy `d_umum_sdm`) untuk melakukan ACC dan Tolak pendaftar Chāryārthī, tanpa mengubah izin/akses fitur lainnya.

## Detail Teknis
1. **`bot/handlers/commands.py`**:
   - Menambahkan helper `async def _can_decide_charyarthi(conn, db, user_id: int) -> bool`:
     - Mengembalikan `True` langsung apabila `is_admin_elevated(user_id)` (0 query tambahan untuk Owner/Admin `.env`).
     - Untuk pengguna lain, memeriksa 1 lookup `user_row`: hanya lolos bila `role` termasuk `(ROLE_OWNER, ROLE_ADMIN, ROLE_INTERNAL)` dan `profile_has_capability(profile_from_row(u_row), "sdm")` bernilai `True`.
   - Memperbarui pengecekan izin pada callback channel pendaftar (`charyarthi:acc` dan `charyarthi:rej`) serta perintah manual `/acc_charyarthi` dan `/reject_charyarthi` agar memakai `_can_decide_charyarthi`, beserta pembaruan teks pesan penolakan (`Hanya Owner, Admin, atau Tim SDM...`).
   - Tidak mengubah `can_approve_profile`, `is_admin_elevated`, `/setting_charyarthi`, ataupun akses fitur lainnya.
2. **Pengujian (`tests/test_charyarthi_sdm_acc_decline.py`)**:
   - Menambahkan 4 unit test (`unittest` + SQLite in-memory) yang memverifikasi matriks otorisasi `_can_decide_charyarthi`, alur callback `charyarthi:acc`/`charyarthi:rej` oleh SDM, penolakan staf non-SDM (`d_editor`) & `purna` dengan sisa profil `d_hrd`, tidak berubahnya izin `setcharyarthi:`, serta alur `/acc_charyarthi` & `/reject_charyarthi`.
3. **Dokumentasi**:
   - Memperbarui `docs/commands.md` dan `docs/architecture.md`.

## Verifikasi
- `./venv/bin/python -m py_compile bot/handlers/commands.py tests/test_charyarthi_sdm_acc_decline.py`: exit code `0`.
- `./venv/bin/python -m unittest tests/test_charyarthi_sdm_acc_decline.py -v`: 4 tests OK.
