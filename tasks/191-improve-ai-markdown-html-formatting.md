# Task 191: Penyempurnaan Konversi Markdown ke HTML Telegram pada `/ai`

## Masalah
Pada output `/ai`, sebagian `**teks**` berhasil menjadi bold, namun sebagian tanda bintang (`*` / `**`) masih muncul mentah pada pesan Telegram, antara lain karena:
- Bullet Markdown `* **Nama:** ...` masih menyisakan `* ` di depan teks bold.
- Penekanan `***bold italic***`, `*italic*`, `__bold__`, dan bold multi-baris dalam satu paragraf (`**baris 1\nbaris 2**`) belum dikonversi dengan benar.
- Heading Markdown (`### Judul`) masih menampilkan tanda `#`.
- `**...**` yang membungkus blok kode `` ```...``` `` menghasilkan `<b><pre>...</pre></b>` yang ditolak Telegram HTML sehingga jatuh ke *plain text* mentah.

## Solusi
- **`bot/handlers/ai.py`**:
  - Memisahkan placeholder `<pre><code>` (`\x00BLK...\x00`) dan inline `<code>` (`\x00INL...\x00`) pada `format_ai_html`.
  - Menambahkan konversi bullet `* ` → `• `, `***...***` → `<b><i>...</i></b>`, bold satu baris & multi-baris dalam satu paragraf (`**...**`), `__...__` → `<b>...</b>` (aman terhadap `snake__case`), `*...*` → `<i>...</i>` (aman terhadap operator `2 * 3 * 4`), `~~...~~` → `<s>...</s>`, link Markdown `[teks](https://...)`, serta heading `# ...` → `<b>...</b>` tanpa nested `<b><b>`.
  - Melindungi blok `<pre>` agar tidak pernah terbungkus `<b>`/`<i>`/`<s>`, dan mencatat warning log bila `_safe_edit` jatuh ke fallback plain text.
- **`tests/test_dhru_ai.py`**: Menambahkan `test_format_ai_html_markdown_variants`.

## Verifikasi
- `venv/bin/python -m py_compile bot/handlers/ai.py tests/test_dhru_ai.py`: **exit code 0**.
- Seluruh test di `tests/test_dhru_ai.py` (14 test) lulus.
