# Task 195: Notifikasi Simpel ke Grup SDM (`SDM_GID`) saat Tombol ACC/Decline Chāryārthī Ditekan

## Ringkasan Perubahan
Menambahkan notifikasi ringkas ke grup Tim SDM (`SDM_GID` dari `.env`) setiap kali tombol ACC atau Tolak pendaftar Chāryārthī di channel pendaftar diklik (`charyarthi:acc` / `charyarthi:rej`).

## Detail Teknis
1. **`bot/settings.py`**:
   - Menambahkan `SDM_GROUP_ID = int(_sdm_gid) if _sdm_gid else None` yang membaca langsung nilai `SDM_GID` dari `.env` tanpa mengubah alias `SDM_GID = SDM_CH_ID` untuk kompatibilitas modul lain (pengiriman soal/jawaban tetap ke `SDM_CH_ID`).
2. **`bot/handlers/commands.py`**:
   - Menambahkan helper `_notify_sdm_group_charyarthi_decision(...)` yang memformat pesan HTML simpel (nama pelamar + username, divisi bila diterima dengan `html.escape`, serta nama pemutus) lalu mengirimkannya ke `SDM_GROUP_ID` secara *best-effort* (`try/except`).
   - Memanggil helper tersebut hanya di cabang callback channel `charyarthi:acc` dan `charyarthi:rej` (tidak pada command `/acc_charyarthi` / `/reject_charyarthi`).
3. **Pengujian & Dokumentasi**:
   - Memperbarui `tests/test_charyarthi_sdm_acc_decline.py` untuk memverifikasi isi notifikasi ke `SDM_GROUP_ID` pada callback ACC & Tolak (termasuk escaping `Editorial &amp; Konten`) serta memastikan command manual tidak mengirim notifikasi ke `SDM_GROUP_ID`.
   - Memperbarui `docs/architecture.md`.

## Verifikasi
- `./venv/bin/python -m py_compile bot/settings.py bot/handlers/commands.py tests/test_charyarthi_sdm_acc_decline.py`: exit code `0`.
- `./venv/bin/python -m unittest tests/test_charyarthi_sdm_acc_decline.py -v`: 4 tests OK.
