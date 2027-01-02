# Botik — TikTok, Facebook, X & UC Drive Downloader Bot

Bot Telegram buat ngunduh video/foto TikTok, video Facebook/Reels, media X/Twitter, dan video dari link share UC Drive, terus dikirim balik ke chat tanpa watermark. Jalan di Koyeb/Railway/Render (ada HTTP health check bawaan).

## Fitur

| Sumber | Yang didukung | Cara kerja |
|---|---|---|
| TikTok | Video tanpa watermark, foto/carousel | scrape endpoint web TikTok (`fetch_tiktok_media_info`) |
| Facebook | Reels, video, link share (`/share/...`, `/share/r/...`, `/share/v/...`), `fb.watch` | **Jalur 1 (utama):** scrape HTML halaman post langsung (`fetch_facebook_media_direct`) → ambil `browser_native_hd_url` / `browser_native_sd_url` dari JSON di HTML. **Jalur 2:** [getmyfb.com](https://getmyfb.com) → link `ssscdn.io`. **Jalur 3:** **yt-dlp**. Semua otomatis fallback berurutan |
| Facebook foto | Postingan foto tunggal & carousel (`/share/p/...`) | Foto diambil langsung dari HTML postingan (og:image + semua `scontent.../t39.30808-6/`, param `ctp` dibuang biar resolusi asli). Kalau FB ngeblok IP server, fallback ke UA bot (`TelegramBot (like TwitterBot)`) yang biasanya lolos login wall — dapatnya foto pertama saja |
| X / Twitter | Video, GIF, foto (maks 4 video / 10 foto per tweet) | `api.fxtwitter.com/status/<id>` → pilih variant MP4 bitrate tertinggi; foto dikirim album dengan `?name=orig` biar resolusi penuh. Kalau fxtwitter balas 404/tombstone, otomatis fallback ke `api.vxtwitter.com` |
| UC Drive | Video dari link share (`uc-share.com/s/...`, `drive.ucweb.com/s/...`) | `POST /1/clouddrive/share/sharepage/v2/detail` → metadata + `stoken` + `fid_token`, lalu `file/v2/play` → URL MP4 full (butuh cookie). **Tanpa cookie cuma dapat preview 120 detik** lewat `video_preview` |

- Deteksi link otomatis dari teks pesan (boleh ada teks lain di sekitarnya).
- Link profil Facebook diabaikan biar bot nggak nyahut di grup.
- Video dikirim pakai metadata durasi/resolusi + thumbnail hasil `ffmpeg`.
- File temp selalu dihapus setelah upload (sukses maupun gagal).

## Struktur

```
bot.py            # semua logika: parser TikTok, parser Facebook, handler Telegram, health check
vid_extract.py    # ekstraktor halaman web video (jalur "web video" / sangetods)
uc_cookie_helper.py  # (opsional) alat bantu normalisasi cookie UC Drive untuk lokal
Dockerfile        # python:3.12-slim + ffmpeg + mediainfo
requirements.txt  # requests, tqdm, pymediainfo, telethon, aiohttp, yt-dlp
NOTES.md          # catatan teknis mendalam: arsitektur, temuan API, log debug, riwayat perbaikan
```

> **Kalau bot tiba-tiba error**, baca dulu [`NOTES.md`](NOTES.md) — di situ ada daftar
> log debug, jebakan header per platform, dan riwayat perbaikan sebelumnya.

## Environment variable

| Nama | Wajib | Default |
|---|---|---|
| `BOT_TOKEN` | ya | — (token dari @BotFather) |
| `API_ID` | ya | — |
| `API_HASH` | ya | — |
| `PORT` | tidak | `8000` |
| `FB_PROXY` | tidak | — (proxy `http://user:pass@host:port` khusus request ke facebook.com, kalau IP server diblok) |
| `FB_COOKIE_FILE` | tidak | path cookie Netscape kalau nggak mau taruh di folder bot |
| `FB_COOKIES_B64` | tidak | isi file cookie yang di-base64 (dipakai kalau deploy di server, misal Railway) |
| `UC_COOKIE_FILE` | tidak | path cookie Netscape untuk ucweb.com |
| `UC_COOKIES_B64` | tidak | isi file cookie UC Drive yang di-base64 (untuk server) |
| `IG_COOKIE_FILE` | tidak | path cookie Netscape untuk instagram.com |
| `IG_COOKIES_B64` | tidak | isi file cookie Instagram yang di-base64 (untuk server) |

Jangan commit nilai aslinya. Kalau jalan di Koyeb, isi lewat tab **Environment**.

### Nama variabel di Railway — ringkas

| Platform | Nama variabel di Railway |
|---|---|
| Facebook | `FB_COOKIES_B64` |
| UC Drive | `UC_COOKIES_B64` |
| Instagram | `IG_COOKIES_B64` |

Semua isinya **base64 satu baris** (tanpa enter) dari file cookie Netscape masing-masing.
Cara bikin isinya:

```bash
base64 -w0 ig_cookies.txt   # output-nya copy semua, paste ke Railway Variables
```

Di Railway: Project → **Variables** → New Variable → nama `IG_COOKIES_B64`, value = hasil base64 tadi → Deploy ulang.

## Jalanin lokal

```bash
python -m venv .venv
.venv\Scripts\activate        # Windows
pip install -r requirements.txt

# ffmpeg + mediainfo harus ada di PATH buat thumbnail & metadata
set BOT_TOKEN=... & set API_ID=... & set API_HASH=...
python bot.py
```

Health check: `http://localhost:8000/health`.

## Deploy (Docker / Koyeb)

```bash
docker build -t botik .
docker run --rm -p 8000:8000 -e BOT_TOKEN=... -e API_ID=... -e API_HASH=... botik
```

Di Koyeb: deploy dari repo, set port `8000` sebagai HTTP port, isi env var di atas. `.session` bot dibuat otomatis di dalam container (`bot_session.session`).

## Deploy ke Railway

`railway.toml` sudah disiapkan (builder Dockerfile + healthcheck `/health`), jadi tinggal:

```bash
npm i -g @railway/cli
railway login
railway init
railway up
```

Di dashboard Railway: **Variables** → `BOT_TOKEN`, `API_ID`, `API_HASH`; **Settings → Networking → Generate Domain** dengan target port `8000`. Railway nyuntik env `PORT` sendiri dan bot sudah baca variabel itu.

Soal biaya: plan **Free** cuma kasih $1 kredit/bulan (RAM maks 0.5 GB per service). Bot yang nyala 24 jam bakal habis kredit dalam beberapa hari, jadi praktis butuh plan **Hobby $5/bulan**. Untuk bot always-on, Koyeb free lebih hemat.

## Cookie Facebook (perlu buat foto dari server)

Postingan foto diambil dengan membaca HTML post. Dari IP datacenter (Railway/VPS) Facebook sering balas login wall, jadi bot butuh cookie sesi login:

1. Login facebook.com di browser, pasang ekstensi "Get cookies.txt LOCALLY", export cookie domain facebook.com → dapat `www.facebook.com_cookies.txt`.
2. Lokal: taruh file itu di folder ini (nama `www.facebook.com_cookies.txt` atau `fb_cookies.txt`), atau set `FB_COOKIE_FILE`.
3. Server (Railway/Koyeb):
   ```bash
   base64 -w0 www.facebook.com_cookies.txt > fb_cookies.b64.txt
   ```
   Copy isi `fb_cookies.b64.txt` ke env var `FB_COOKIES_B64`, lalu hapus file b64-nya.
4. File cookie masuk `.gitignore` dan `.dockerignore` — jangan sampai ke-commit atau ke image.

Cookie `c_user`/`xs` biasanya tahan ~1 tahun, tapi bisa mati kalau logout/ganti password. Kalau foto berhenti ke-load, cek log (`facebook page ditolak:` / `facebook foto via UA bot: 0`) lalu export ulang cookie-nya.

Tanpa cookie bot tetap jalan: foto biasanya cuma dapat yang pertama (via UA bot), video tetap normal.

## Cookie UC Drive (opsional — buat file penuh)

Link share UC Drive bisa dibaca tanpa login, tapi API preview cuma mengirim **potongan 120 detik pertama**. Untuk dapat file utuh, bot memanggil endpoint `file/v2/play` (yang dipakai web UC Drive sendiri) — dan itu butuh cookie sesi login.

Tanpa cookie, `file/v2/play` dibalas `code 15000`, jadi cookie memang wajib untuk file penuh.

### Setup di Railway (tanpa menjalankan apa pun)

Bot **menormalkan domain cookie sendiri saat start**, jadi cukup paste base64 mentah hasil export:

1. **Login** ke `https://drive.ucweb.com` di browser desktop.
2. **Export cookie** pakai ekstensi "Get cookies.txt LOCALLY" → simpan sebagai `drive.ucweb.com_cookies.txt`.
3. **Base64-kan** file itu:
   ```bash
   base64 -w0 drive.ucweb.com_cookies.txt
   ```
   (Windows PowerShell: `[Convert]::ToBase64String([IO.File]::ReadAllBytes("drive.ucweb.com_cookies.txt"))`)
4. **Railway → Variables** → tambah `UC_COOKIES_B64` = hasil base64 tadi (satu baris, tanpa spasi/enter).
5. **Redeploy.** Saat start, log akan menampilkan:
   ```
   cookie uc drive: 2 cookie disiapkan (domain .ucweb.com)
   ```
   Kalau baris itu muncul, cookie sudah siap dipakai.

Tidak perlu menjalankan `uc_cookie_helper.py` — itu cuma alat bantu opsional untuk lokal.

### Setup lokal

Taruh `drive.ucweb.com_cookies.txt` (atau `uc_cookies.txt`) di folder repo, atau set `UC_COOKIE_FILE`. Bot menormalkan domainnya otomatis dan **tidak mengubah file asli** — hasil normalisasi ditulis ke `downloads/bot_temp/`.

### Kenapa domain cookie perlu dinormalkan (jebakan)

Bot memanggil API di **`m-intldrive.ucweb.com`**, tapi kamu login di **`drive.ucweb.com`**. Cookie hasil export biasanya host-only atau discope ke `.drive.ucweb.com` — dan cookie seperti itu **tidak dikirim** ke `m-intldrive.ucweb.com`. Akibatnya request `save` tetap dianggap belum login.

Bot melebarkan semua cookie `ucweb.com` ke `.ucweb.com` secara otomatis. Sudah diuji: header `Cookie` yang keluar ke `m-intldrive.ucweb.com` berisi cookie tersebut.

### Kalau masih gagal

Cek log container:

| Log | Arti |
|---|---|
| `cookie uc drive: tidak ada cookie ucweb.com di file itu` | Export salah domain — pastikan sedang login di drive.ucweb.com |
| `UC_COOKIES_B64 gagal dipakai: Incorrect padding` | Base64 terpotong / ada enter — copy ulang satu baris penuh |
| `uc drive save gagal: code=15000` | Cookie tidak valid / sudah expired → export ulang |
| `uc drive save gagal: code=...` (lain) | `stoken` expired → kirim ulang link-nya |
| `uc drive save task gagal` | Kuota drive akun penuh (file hasil `save` beneran menempati ruang) |
| `uc drive download gagal: code=...` | File sudah di-save tapi link download ditolak |

Cookie `__puus` biasanya tahan lama, tapi bisa mati kalau logout. Kalau file penuh berhenti jalan padahal sebelumnya bisa, export ulang cookie-nya.

**Tanpa cookie bot tetap jalan** — cuma dapat preview 120 detik, dan caption video diberi tanda `⚠️ Preview 120s dari total 300s (bukan file penuh)`.

## Catatan perawatan

> Detail lengkap (arsitektur, temuan API, tabel log debug, riwayat perbaikan) ada di
> **[`NOTES.md`](NOTES.md)**. Bagian di bawah ini ringkasannya saja.

### Facebook — urutan jalur (penting kalau ada error)

`handle_facebook_message()` mencoba 3 jalur berurutan. Kalau Facebook rusak lagi, cek log untuk tahu jalur mana yang gagal:

1. **`fetch_facebook_media_direct()`** — GET halaman post pakai `FACEBOOK_PAGE_HEADERS`, lalu `extract_facebook_video_urls()` ambil URL video dari HTML.
   - Header **wajib** ada `Sec-Fetch-Dest/Mode/Site` + `Upgrade-Insecure-Requests`. Tanpa itu Facebook balas **HTTP 400**.
   - URL video di HTML bentuknya JSON-escaped (`https:\/\/...`), jadi harus lewat `_unescape_fb_url()`.
   - Pola yang dicari (urut prioritas): `"browser_native_hd_url"` → `"playable_url_quality_hd"` → `"browser_native_sd_url"` → `"playable_url"`.
   - Kalau pola ini berubah, sesuaikan `extract_facebook_video_urls()`.
   - Kalau halaman browser penuh kena login wall, otomatis **retry pakai UA bot** (`TelegramBot (like TwitterBot)`) yang dapat halaman ringan berisi `og:image`/`og:video`.
   - Log gagal: `facebook: kena login wall (status=... bytes=...)` atau `facebook: halaman bertanda video tapi URL video nggak ketemu`.
2. **`fetch_facebook_media_info()`** (getmyfb.com) — sering balas **429 `captcha_required`** dari IP datacenter. Kalau markup `/process` berubah, sesuaikan `parse_getmyfb_html()`. Endpoint: `POST https://getmyfb.com/process` form `id=<url>&locale=en` + header `HX-Request: true`; sukses ditandai header `hx-trigger: resultsuccess`, gagal `resultfail`/`resultisprivate`. Log: `getmyfb gagal: status=... trigger=... body='...'`.
3. **`download_facebook_via_ytdlp()`** — paling akhir. Masih andal untuk **reel**, tapi sering gagal untuk post video tipe-foto. Log: `yt-dlp gagal: ...`.

### Facebook — deteksi tipe post

- `page_is_video_post()` cek `"__typename":"Video"` / `"is_video":true` / `browser_native_hd_url` / `playable_url`.
- **Jangan asumsikan `/share/XXXX/` itu video** — bisa foto. Kalau bukan video, `_parse_facebook_photos()` yang jalan.
- Link download `ssscdn.io` (jalur getmyfb) cuma valid sementara (token base64) — download harus langsung setelah scrape.
- Unduh file dari `fbcdn`/`scontent` pakai UA Chrome + `Referer: https://www.facebook.com/` → 200 OK.

### Facebook — jebakan login wall (penting!)

Facebook membalas **HTTP 200** untuk halaman login, jadi status code saja tidak cukup. `signed_out_page()` yang menentukan:

- Judul halaman login adalah **`Log in to Facebook`** (bukan "Log into Facebook").
- Tag `<title>` bisa berada di **~67 KB** dalam dokumen — jangan batasi pencarian ke beberapa KB pertama.
- **Jangan pakai ukuran body sebagai penanda validitas.** Halaman login bisa **400 KB**, sedangkan halaman ringan UA bot yang berisi `og:image` cuma **~1.7 KB**. Karena itu `_fb_get_page()` mengecek login wall **lebih dulu**, baru ukuran.
- Halaman ringan UA bot tetap diterima kalau mengandung `og:image` / `og:video`.

Kalau suatu saat foto/video Facebook tiba-tiba gagal padahal sebelumnya jalan, cek log `facebook: kena login wall` — biasanya IP server diblok atau cookie expired.

### X / Twitter — dua API berlapis

`fetch_twitter_media_info()` mencoba dua penyedia:

1. **`_fetch_twitter_fx()`** — `api.fxtwitter.com/status/<id>`. Jalur utama, struktur JSON rapi (`media.all`).
2. **`_fetch_twitter_vx()`** — `api.vxtwitter.com/status/<id>`. Fallback kalau fxtwitter balas **404 `tombstone` / `unavailable`**, yang sering terjadi untuk **tweet baru** (baru beberapa jam) atau tweet yang dibatasi.

Jebakan penting:

- **vxtwitter memblokir User-Agent browser.** Pakai UA Chrome → **403 "Just a moment..."** (Cloudflare). UA non-browser (`curl/8.5.0`, `python-requests`, atau tanpa UA) → **200 OK**. Karena itu ada konstanta terpisah `VXTWITTER_HEADERS` — **jangan** pakai `DEFAULT_HEADERS` di sana.
- Struktur JSON vxtwitter berbeda: `media_extended[]` (bukan `media.all`), `type` = `video`/`gif`/`image`, `size{width,height}`, `duration_millis`, `user_screen_name`, `date`.
- fxtwitter membalas **HTML** (bukan JSON) untuk ID yang tidak valid → langsung dianggap `notfound`, tanpa retry.

Log: `fxtwitter notfound untuk <id>, coba vxtwitter` lalu `vxtwitter ok untuk <id>` = fallback bekerja normal.

### UC Drive — alur 3 langkah

`fetch_uc_drive_media()` menjalankan urutan:

1. **`fetch_uc_drive_info()`** — `POST https://m-intldrive.ucweb.com/1/clouddrive/share/sharepage/v2/detail` dengan body `{pwd_id, passcode:"", force:0, page:1, size:50, ...}`. Hasilnya metadata file + **`stoken`** + **`fid_token`** (dua token ini wajib untuk langkah berikutnya).
2. **`fetch_uc_drive_full()`** — hanya jalan kalau ada cookie. `POST /1/clouddrive/file/v2/play?fve=1.8.8&pr=UCBrowser&fr=pc&...` dengan body `{fid, fid_token, pwd_id, stoken}` + header `x-clouddrive-st: <stoken>` → pilih `video_info.url` dengan `size` terbesar.
3. **`fetch_uc_drive_preview()`** — fallback tanpa cookie. `GET .../sharepage/video_preview?fid=&fid_token=&pwd_id=&stoken=` + header `x-clouddrive-st: <stoken>` → URL MP4 potongan 120 detik.

Jebakan penting:

- **Header `X-U-Req-Res-Encoding: no` wajib ada.** Tanpa itu respons UC Drive dienkripsi (`x-u-content-encoding: wg`) dan JSON-nya tidak bisa diparse. Header ini juga dipakai web UC Drive sendiri.
- **Error UC Drive tetap dibalas JSON**, sering dengan HTTP 404. Jadi `_uc_post_json()` memparse body **tanpa peduli status code** — jangan tambahkan `raise_for_status()`.
- Kode error yang perlu dikenali: `41006` / pesan `"does not exist"` → link mati (`{"error":"notfound"}`); pesan mengandung `passcode` atau kode `41016`/`41017` → link privat (`{"error":"private"}`).
- `stoken` punya masa berlaku. Kalau `play` gagal padahal cookie masih hidup, ambil ulang info share-nya (jangan cache `stoken`).
- Alur lama `save` → `file/download` selalu balas `code 15000 inner error` meski cookie valid, jadi diganti ke `file/v2/play`.

Log: `uc full gagal: ...` (lanjut ke preview), `uc preview gagal: ...` (gagal total).

### Lain-lain

- **getmyfb.com** itu situs pihak ketiga, markup-nya bisa berubah kapan saja.
- TikTok scraping gampang kena rate limit kalau dipakai rame-rame.
- `ffmpeg` + `mediainfo` harus ada di PATH. Tanpa `ffmpeg`, `generate_thumbnail()` diam-diam return `None` (video tetap terkirim, cuma tanpa thumbnail) — ini normal di dev container.

## Uji cepat tanpa Telegram

```bash
# butuh env dummy biar import bot.py lolos
API_ID=1 API_HASH=x BOT_TOKEN=x python -c "
import bot
print(bot.fetch_facebook_media_direct('https://www.facebook.com/share/1AHUomHxPE/'))
"
```

Kalau hasilnya `{'type': 'video', 'play': 'https://...', 'quality': 'HD'}` berarti jalur utama sehat. Kalau `None`, cek log `facebook page ditolak:` — biasanya IP diblok atau header berubah.

Uji UC Drive:

```bash
API_ID=1 API_HASH=x BOT_TOKEN=x python -c "
import bot
info = bot.fetch_uc_drive_info('75a3022012de4')
print(info)
print(bot.fetch_uc_drive_preview(info))
"
```

`info` berisi `file_name`, `size`, `duration`, `stoken`. Kalau `{'error': 'notfound'}` berarti share ID salah/link mati; `{'error': 'private'}` berarti butuh passcode.
