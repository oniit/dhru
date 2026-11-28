# Task 179: Fix `UnboundLocalError` di `cmd_kick` dan Pembersihan `commands.py`

## Akar Masalah
1. **`UnboundLocalError` pada `cmd_kick`** ([`bot/handlers/commands.py`](../bot/handlers/commands.py)):
   - Setelah penghapusan `import asyncio, json` pada blok polling fallback di commit sebelumnya, masih tersisa `import asyncio` lokal pada bagian pengecekan grup via PM di dalam `cmd_kick`.
   - Keberadaan `import asyncio` lokal tersebut membuat Python memperlakukan `asyncio` sebagai variabel lokal di seluruh body `cmd_kick`, sehingga pemanggilan `await asyncio.sleep(0.5)` pada cabang fallback resolusi `@username` (ketika `resolve_usernames_via_ipc` tidak tersedia) melempar `UnboundLocalError` sebelum tercapainya import lokal tersebut.
2. **Import Lokal Redundan & `bare except:`**:
   - `cmd_all` masih memiliki `import asyncio, json` dan `import logging` lokal serta blok `except:` tanpa tipe exception saat menghapus pesan `⏳ Mohon menunggu...`.
   - `_execute_mention_batch` masih memiliki `import html` dan `import random` lokal meskipun keduanya sudah di-import di level modul.

## Perubahan Teknis
- **[`bot/handlers/commands.py`](../bot/handlers/commands.py)**:
  - Menghapus `import asyncio` lokal di dalam `cmd_kick` agar seluruh fungsi memakai modul `asyncio` yang di-import di top-level.
  - Menghapus `import asyncio, json` dan `import logging` lokal di dalam `cmd_all` (menggunakan `log.error(...)` dan import top-level), serta mengganti `except:` menjadi `except Exception:`.
  - Menghapus `import html` dan `import random` lokal di dalam `_execute_mention_batch`.

## Verifikasi
- `py_compile` dan pemeriksaan AST pada `bot/handlers/commands.py` memastikan 0 `UnboundLocalError` risk dan 0 `bare except`.
- Seluruh 10 test pada [`tests/test_username_dedup_and_resolution.py`](../tests/test_username_dedup_and_resolution.py), 5 test pada [`tests/test_presensi_strict_and_kick.py`](../tests/test_presensi_strict_and_kick.py), serta 3 skenario regresi (cabang fallback `cmd_kick`, `_execute_mention_batch`, dan cleanup `cmd_all`) lulus (18/18 passed).
