# Task 183: Perbaikan Role `functionResponse` Gemini REST API (`/ai`)

## Masalah & Penyebab (Root Cause)
Saat pengguna memicu `/ai` dengan pertanyaan yang membuat model memanggil tool database (`functionCall`), putaran kedua ke endpoint REST Gemini `v1beta` (`streamGenerateContent?alt=sse`) gagal dengan HTTP 400:
```text
Role 'function' is not supported. Please use a valid role: user, model. (INVALID_ARGUMENT)
```
Hal ini terjadi karena `bot/handlers/ai.py` di dalam `_stream_gemini_sse` mengirim `functionResponse` dengan `{"role": "function", "parts": fn_response_parts}`, padahal REST API Gemini `v1beta` hanya menerima `role` `"user"` dan `"model"` (bagian `functionResponse` wajib dikirim dengan `"role": "user"`).

## Solusi
- **`bot/handlers/ai.py`**: Mengubah `turn_contents.append({"role": "function", "parts": fn_response_parts})` menjadi `turn_contents.append({"role": "user", "parts": fn_response_parts})`.
- **`tests/test_dhru_ai.py`**: Memperbarui assertion pada `test_gemini_tool_roundtrip_preserves_thought_signature` agar memverifikasi `fn_turn["role"] == "user"`.

## Verifikasi
- `venv/bin/python -m py_compile bot/handlers/ai.py tests/test_dhru_ai.py`: **exit code 0**.
- Menjalankan test `test_gemini_tool_roundtrip_preserves_thought_signature` dan test terkait di `tests/test_dhru_ai.py` via `venv/bin/python`: lulus.
