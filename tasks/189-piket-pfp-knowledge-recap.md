# Task 189: Rekap Panduan Piket PFP ke `config/dhruva_knowledge.md`

## Ringkasan Perubahan
- **`config/dhruva_knowledge.md`**: Mengisi bagian `## 7. Piket PFP` secara padat (menyelaraskan kepadatan redaksi Sections 1–6 tanpa menghapus informasi agar total tetap di bawah batas pembacaan `6.000` karakter pada `bot/handlers/ai.py`) dengan seluruh poin resmi Piket PFP:
  - Persiapan: grup piket (`https://t.me/+e0dN6mIzHMM4ODhl`), daftar LPM PFP (`t.me/tutorpfpdhruva/84`: `@LPMPFPRIGEL`, `@LPMSFSDI`, `@lpmpfpvate`, `@lpm_pfp`), atau login akun piket Dhruva.
  - Ketentuan: minimal tukar `110` post, bisa dicicil sejak pagi, selesai `< 15.00 WIB`, serta wajib memantau 2 cara (bukan opsi): minta dihubungi (`t.me/tutorpfpdhruva/80`) & hubungi duluan (`t.me/tutorpfpdhruva/82`).
  - Bot yang dihindari: NSFW, postingan bukan hari ini, atau jadwal di deskripsi bot tidak buka pada hari piket.
  - Alur & BBC lengkap (`OPEN PFP @dhruvapfp_bot`, BBC balasan `t.me/tutorpfpdhruva/46`, BBC hubungi duluan `t.me/tutorpfpdhruva/49`, link format `t.me/tutorpfpdhruva/2`, `@Dhruvakeep`, `@Dhruva_PFP`, `@DhruvaPoster`) serta format kirim ke `@idhrubot` (`/pfp link_awal to link_akhir` dan `/pfp link_post`).

## Verifikasi
- `ai._load_dhruva_knowledge()`: **5.931 karakter** (`< 6.000`, utuh hingga kalimat akhir tanpa terpotong), `SYS_PROMPT_LEN = 7825`.
- `python -m pytest tests/test_dhru_ai.py -v`: **12 passed in 1.74s**.
