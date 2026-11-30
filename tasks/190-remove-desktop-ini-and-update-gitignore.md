# Task 190: Hapus Pelacakan `desktop.ini` dan Pembaruan `.gitignore`

## Ringkasan Tugas
Menghapus file sistem bawaan Windows `desktop.ini` dari pelacakan git (`assets/Open_Serif/desktop.ini`) dan menambahkan aturan pengabaian ke `.gitignore` agar tidak lagi menyebabkan konflik atau perbedaan state (*dirty working tree*) saat pengguna berpindah-pindah komputer.

## Penyebab Masalah
1. **File Sistem Windows / OneDrive**:
   - `desktop.ini` adalah file konfigurasi tersembunyi yang digenerate otomatis oleh Windows Explorer dan OneDrive untuk menyimpan pengaturan kustomisasi folder (ikon, tampilan, dan atribut sinkronisasi).
   - Karena direktori proyek berada di dalam folder OneDrive, Windows otomatis memodifikasi atau menghapus file ini antar PC.
2. **Terlacak di Repositori Git**:
   - Sebelumnya, file `assets/Open_Serif/desktop.ini` tidak sengaja ter-commit ke dalam repositori git dan belum dimasukkan ke `.gitignore`.
   - Akibatnya, setiap kali Windows mengubah atau menghapus file ini, git mendeteksi perubahan lokal (`deleted: assets/Open_Serif/desktop.ini`) yang memblokir proses `git pull` secara otomatis.

## Perubahan yang Dilakukan
1. **Menghapus dari Git Index**:
   - Menjalankan `git rm assets/Open_Serif/desktop.ini` untuk mencabut pelacakan file tersebut dari git.
2. **Pembaruan `.gitignore`**:
   - Menambahkan aturan:
     ```gitignore
     desktop.ini
     **/desktop.ini
     Thumbs.db
     .DS_Store
     ```
   - Aturan ini memastikan bahwa semua file `desktop.ini` (dan file cache OS lain seperti `Thumbs.db` dan `.DS_Store`) diabaikan sepenuhnya di seluruh subfolder proyek pada komputer mana pun.

## Hasil
- `git pull` berhasil menyinkronkan 5 commit terbaru dari `origin/main`.
- Repositori bersih dari file metadata sistem operasi.
