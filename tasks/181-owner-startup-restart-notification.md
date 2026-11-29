# Task 181: Notifikasi Chat Otomatis ke Owner Saat Bot Start / Restart

## Latar Belakang
Sebelumnya, bot hanya memberikan notifikasi saat restart melalui berkas `.restart.json` yang dibuat oleh perintah Telegram `/reload`. Ketika bot dijalankan atau di-restart dari luar Telegram (misalnya `systemctl start/restart botdhru`, reboot VPS, crash auto-restart, atau eksekusi manual `main.py`), Owner tidak menerima kabar apa pun di chat saat bot sudah aktif kembali.

## Implementasi Teknis
- **`main.py`**:
  - Menambahkan helper `_notify_owner_startup(application, via_reload_command=...)` yang membaca `settings.OWNER_ID` secara dinamis dan mengirim pesan status `🟢 Bot aktif & siap digunakan!` beserta sumber (`startup / restart sistem` atau `command /reload`) dan timestamp WIB (`bot.timefmt.format_local_time`) ke private chat Owner.
  - Memperbarui `post_init` agar tetap memproses `.restart.json` saat berasal dari `/reload`, namun otomatis memanggil `_notify_owner_startup` pada setiap startup/restart ketika notifikasi belum terkirim langsung di PM Owner (mencakup startup normal, restart `systemctl`, `/reload` dari grup, maupun fallback saat `edit_message_text` gagal).
  - Menstandarkan impor (`json`, `os`, `time`, `bot.settings`, `bot.timefmt`) di header modul dan membungkus pengiriman pesan dengan `try...except` agar error Telegram API (misal `OWNER_ID` belum pernah `/start` atau jaringan bermasalah) tidak menghalangi proses booting bot.
- **`tests/test_startup_notify.py`**:
  - Menambahkan 6 unit test offline (`unittest.IsolatedAsyncioTestCase`) yang menguji: startup normal tanpa `.restart.json`, `/reload` di PM Owner (tanpa pesan ganda), `/reload` di grup (edit grup + notif PM Owner), fallback DM saat edit `.restart.json` gagal, skip saat `OWNER_ID == 0`, dan ketahanan startup saat `send_message` gagal.
- **`docs/architecture.md` & `docs/commands.md`**:
  - Memperbarui dokumentasi arsitektur poin 26 dan catatan perilaku `/reload`.

## Verifikasi
- `venv/bin/python -m py_compile main.py`: **exit code 0**.
- `venv/bin/python -m unittest tests/test_startup_notify.py -v`: **6 tests OK**.
- `venv/bin/python tests/test_help_and_export_json.py`: **ALL TESTS PASSED! (5/5 Suites)**.
