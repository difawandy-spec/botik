# NOTES — catatan teknis & riwayat perbaikan

Dokumen ini menyimpan detail teknis yang terlalu dalam untuk README: arsitektur,
temuan API, jebakan header, dan log debug. **Tujuannya supaya kalau bot rusak lagi
beberapa bulan kemudian, tidak perlu meneliti dari nol.**

Terakhir diperbarui: **11 Desember 2026**

---

## 1. Arsitektur `bot.py`

- Env wajib: `BOT_TOKEN`, `API_ID`, `API_HASH` — dibaca lewat `_require_env()` yang
  memanggil `SystemExit` kalau kosong. **Tidak ada nilai default hardcoded.**
- Env opsional: `PORT` (8000), `MAX_UPLOAD_MB` (1900), `FB_PROXY`,
  `FB_COOKIE_FILE`, `FB_COOKIES_B64`, `UC_COOKIE_FILE`, `UC_COOKIES_B64`.
- `TEMP_DIR = downloads/bot_temp` — semua file temp dihapus di blok `finally`.
- Health check: aiohttp di `0.0.0.0:PORT`, route `/` dan `/health`.
- Client: `TelegramClient(BASE_DIR/bot_session, API_ID, API_HASH)` lalu
  `client.start(bot_token=BOT_TOKEN)`.
- `yt_dlp` di-import dalam `try/except ImportError` → bot tetap jalan tanpa yt-dlp.
- Metadata video: `get_video_metadata()` (pymediainfo) + `generate_thumbnail()`
  (ffmpeg, ambil frame di detik ke-2).

### Alur per sumber

| Sumber | Fungsi utama |
|---|---|
| TikTok | `resolve_tiktok_url` → `extract_media_id` → `get_data_ssstik` → fallback `get_data_musicaldown` |
| Facebook | `handle_facebook_message` → 3 jalur berurutan (lihat §2) |
| Facebook foto | `send_facebook_photos` → `fetch_facebook_photos` → `_parse_facebook_photos` |
| X / Twitter | `fetch_twitter_media_info` → `_fetch_twitter_fx` → fallback `_fetch_twitter_vx` |
| UC Drive | `fetch_uc_drive_media` → `fetch_uc_drive_info` → `fetch_uc_drive_full` (butuh cookie, lewat `file/v2/play`) → fallback `fetch_uc_drive_preview` |
| Web video | `find_web_video_url` → `vid_extract` (sangetods) |

`message_handler` mencocokkan regex berurutan: **UC Drive → web video → Twitter → Facebook → TikTok**.
UC Drive dicek paling awal karena pola `/s/<id>`-nya pendek dan bisa tertukar dengan pola lain.

---

## 2. Facebook — 3 jalur berurutan

`handle_facebook_message()` mencoba berurutan, berhenti di jalur pertama yang berhasil:

1. **`fetch_facebook_media_direct(url)`** — jalur utama (ditambahkan Des 2026).
   Scrape HTML halaman post langsung, tanpa layanan pihak ketiga.
2. **`fetch_facebook_media_info(url)`** — getmyfb.com `POST /process`.
3. **`download_facebook_via_ytdlp(url, dir, base)`** — fallback terakhir.

### Temuan terverifikasi (Des 2026)

- `getmyfb.com` membalas **429 `captcha_required`** dari IP datacenter → jalur lama praktis mati.
- `yt-dlp` masih OK untuk **reel** (`/share/r/...`), tapi gagal untuk post video tipe-foto.
- **Jalur andal**: GET halaman post dengan `FACEBOOK_PAGE_HEADERS` — Chrome UA +
  `Sec-Fetch-Dest/Mode/Site` + `Upgrade-Insecure-Requests`.
  **Tanpa header `Sec-Fetch-*` → Facebook balas HTTP 400.**
- URL video ada di HTML sebagai JSON-escaped (`https:\/\/...`), jadi wajib lewat
  `_unescape_fb_url()`. Pola yang dicari, urut prioritas:
  1. `"browser_native_hd_url"`
  2. `"playable_url_quality_hd"`
  3. `"browser_native_sd_url"`
  4. `"playable_url"`
- Tipe post dideteksi dari `"__typename":"Video"` vs `"__typename":"Photo"`.
  `page_is_video_post()` juga mengecek `"is_video":true`.
- **`/share/XXXX/` bisa berupa FOTO, bukan video** — jangan pernah diasumsikan video.
- Unduh file dari `fbcdn`/`scontent` pakai UA Chrome + `Referer: https://www.facebook.com/` → 200 OK.
- `_fb_get_page()`: GET homepage dulu (ambil cookie), lalu GET post; retry 2x;
  status 400/404/410 → langsung `return None`.

---

## 3. Facebook — jebakan login wall (bug yang pernah terjadi)

Kasus nyata: `https://www.facebook.com/share/1Fou8RNKWE/` gagal total.
Ternyata ada **4 bug berlapis** di `_fb_get_page()` / `signed_out_page()`:

| # | Bug | Akibat |
|---|---|---|
| 1 | Mencari string `'log into facebook'`, padahal judul asli **`Log in to Facebook`** | Login wall tidak terdeteksi |
| 2 | Regex `<title>` dibatasi `page[:20000]`, padahal title ada di **~67 KB** | Deteksi title selalu gagal |
| 3 | `len(body) >= 5000` dicek **sebelum** cek login wall | Halaman login 400 KB dianggap valid |
| 4 | Halaman ringan UA bot (~1.7 KB) dibuang karena `< 5000` byte | `og:image` yang dibutuhkan ikut terbuang |

Bug #4 yang paling fatal: UA bot **berhasil** mendapat halaman berisi `og:image`
foto tersebut, tapi dibuang oleh filter ukuran.

### Aturan yang harus dipegang

> **Jangan pakai ukuran body sebagai penanda validitas halaman Facebook.**
> Halaman login bisa **400 KB**, sedangkan halaman berguna bisa **1.7 KB**.

- Facebook membalas **HTTP 200** untuk halaman login → status code saja tidak cukup.
- `signed_out_page()` harus dicek **lebih dulu**, baru ukuran body.
- Halaman ringan tetap diterima kalau mengandung `og:image` / `og:video`.
- `fetch_facebook_media_direct()` punya **fallback UA bot** kalau halaman browser
  penuh kena login wall.

---

## 4. X / Twitter — dua API berlapis

`fetch_twitter_media_info()` mencoba dua penyedia:

1. **`_fetch_twitter_fx()`** — `api.fxtwitter.com/status/<id>`. Jalur utama,
   struktur JSON rapi (`media.all`).
2. **`_fetch_twitter_vx()`** — `api.vxtwitter.com/status/<id>`. Fallback kalau
   fxtwitter balas **404 `tombstone` / `unavailable`**.

### Temuan terverifikasi (Des 2026)

- fxtwitter membalas **404 `tombstone`** untuk **tweet baru** (baru beberapa jam)
  atau tweet yang dibatasi — padahal tweet-nya ada dan valid.
- vxtwitter **masih bisa** mengambil tweet tersebut.
- **vxtwitter dilindungi Cloudflare dan MEMBLOKIR UA browser.** Hasil uji:

  | User-Agent | Status |
  |---|---|
  | Chrome (`DEFAULT_HEADERS`) | ❌ **403** "Just a moment..." |
  | `curl/8.5.0` | ✅ 200 |
  | `python-requests` | ✅ 200 |
  | tanpa UA | ✅ 200 |

  Karena itu ada konstanta terpisah `VXTWITTER_HEADERS`.
  **Jangan pakai `DEFAULT_HEADERS` untuk vxtwitter.**
- Struktur JSON vxtwitter berbeda dari fxtwitter:

  | fxtwitter | vxtwitter |
  |---|---|
  | `tweet.media.all[]` | `media_extended[]` |
  | `type`: `video`/`gif`/`photo` | `type`: `video`/`gif`/`image` |
  | `width`, `height` | `size{width,height}` |
  | `duration` (detik) | `duration_millis` |
  | `author.screen_name` | `user_screen_name` |
  | `created_at` | `date` |

- fxtwitter membalas **HTML** (bukan JSON) untuk ID tidak valid → langsung
  dianggap `notfound`, tanpa retry (menghemat ~4 detik).
- Foto selalu dipaksa ke resolusi asli lewat `_norm_twitter_photo_url()` (`?name=orig`).

---

## 5. UC Drive — file penuh lewat `file/v2/play`

Link share UC Drive (`uc-share.com/s/<id>`, `drive.ucweb.com/s/<id>`) bisa dibaca
tanpa login, tapi API preview hanya mengirim **potongan 120 detik pertama**.
Untuk file utuh, bot memakai endpoint **`/1/clouddrive/file/v2/play`** dengan
cookie sesi login (endpoint ini yang dipakai web UC Drive sendiri untuk stream).

`fetch_uc_drive_media()` menjalankan urutan:

1. **`fetch_uc_drive_info(share_id)`** — `POST {UC_API_BASE}/1/clouddrive/share/sharepage/v2/detail`
   dengan body `{pwd_id, passcode:"", force:0, page:1, size:50, fetch_total:1, ...}`.
   Hasil: metadata file + **`stoken`** + **`fid_token`** (dua token ini wajib untuk
   langkah berikutnya).
2. **`fetch_uc_drive_full(info)`** — hanya jalan kalau ada cookie.
   `POST {UC_API_BASE}/1/clouddrive/file/v2/play?<UC_PLAY_QUERY>`
   body `{fid, fid_token, pwd_id, stoken}` + header `x-clouddrive-st: <stoken>`.
   Respons `data.video_list[]` → pilih `video_info.url` dengan `size` terbesar
   (URL OSS signed, bisa di-GET langsung dengan Range).
3. **`fetch_uc_drive_preview(info)`** — fallback tanpa cookie.
   `GET .../sharepage/video_preview?fid=&fid_token=&pwd_id=&stoken=`
   + header `x-clouddrive-st: <stoken>` → URL MP4 potongan 120 detik.

### Kenapa `play`, bukan `save` → `file/download`

Alur lama (`save` → poll task → `file/download`) membalas **`code=15000
inner error`** terus-menerus meski cookie valid (user sudah login ulang &
export ulang cookie, tetap gagal). Sementara `file/v2/play` dengan cookie yang
sama langsung balas `code: 0` dan URL penuh. Jadi `fetch_uc_drive_full()` sekarang
pakai `play`; `UC_SAVE_API`/`UC_FILE_DOWNLOAD_API` dibiarkan di kode tapi tidak
dipakai di jalur utama.

### Query & respons `file/v2/play` (terverifikasi Jan 2027)

- `UC_PLAY_QUERY = "ve=&fve=1.8.8&pr=UCBrowser&fr=pc&cc=&sys=win32&ut=&ch=&pc="`
  — `fve` = versi frontend UC Drive (`1.8.8`), `pr=UCBrowser`, `fr=pc`.
- Tanpa cookie → `code: 15000` (`joinKeys key[1] cannot be null`). Dengan cookie
  → `code: 0`, `data.video_list[]` berisi tiap resolusi; tiap entri punya
  `video_info.url` (signed aliyuncs URL, berlaku ±3 jam), `size`, `duration`,
  `width`, `height`.
- URL hasil `play` bisa di-GET langsung (200/206 `video/mp4`, dukung `Range`).
  `HEAD` bisa 403 (OSS menolak HEAD) — jangan pakai HEAD buat cek. Cukup GET.
- `stoken` tetap punya masa berlaku: kalau `play` gagal padahal cookie hidup,
  ambil ulang info share-nya.

### Temuan terverifikasi (Des 2026)

- **Header `X-U-Req-Res-Encoding: no` WAJIB ada.** Tanpa itu respons UC Drive
  dienkripsi (`x-u-content-encoding: wg`) dan JSON-nya tidak bisa diparse.
  Header ini juga dipakai web UC Drive sendiri.
- **Error UC Drive tetap dibalas JSON**, sering dengan **HTTP 404**. Jadi
  `_uc_post_json()` memparse body **tanpa peduli status code** —
  **jangan** tambahkan `raise_for_status()`.
- Kode error yang perlu dikenali:

  | Respons | Arti | Return |
  |---|---|---|
  | `code: 41006` / pesan `"does not exist"` | link mati / share ID salah | `{"error": "notfound"}` |
  | pesan mengandung `passcode` / `code: 41016` / `41017` | link privat | `{"error": "private"}` |

- `stoken` punya masa berlaku. Kalau `play`/`file/download` gagal padahal cookie
  masih hidup, **ambil ulang info share-nya** — jangan cache `stoken`.
- File hasil `save` **beneran masuk ke drive akun** yang cookie-nya dipakai,
  jadi kuota bisa penuh kalau dipakai terus (karena itu jalur utama sekarang `play`).
- Tanpa cookie, caption video diberi tanda
  `⚠️ Preview 120s dari total 300s (bukan file penuh)` supaya user tahu.

### Jebakan domain cookie (penyebab "cookie sudah diisi tapi tetap preview")

Ini bug paling mudah kena saat setup cookie. Terverifikasi Des 2026:

- Bot memanggil API di **`m-intldrive.ucweb.com`**, tapi user login di
  **`drive.ucweb.com`**.
- `drive.ucweb.com` menaruh cookie sebagai **host-only** (`domain='drive.ucweb.com'`,
  tanpa titik di depan). Cookie host-only **tidak dikirim** ke host lain.
- Cookie hasil export juga sering discope ke `.drive.ucweb.com` — itu pun
  **tidak cocok** dengan `m-intldrive.ucweb.com`.
- Akibatnya `save` tetap dianggap belum login dan membalas:

  ```json
  {"status":500,"code":15000,"message":"inner error, requestId ..."}
  ```

  **`code 15000` = cookie tidak terkirim / tidak valid**, bukan masalah `stoken`.

**Solusi:** `_normalize_uc_cookie_file()` di `bot.py` melebarkan semua cookie
`ucweb.com` ke `.ucweb.com` + `include_sub=TRUE` **secara otomatis saat runtime**.
Jadi user cukup paste base64 mentah hasil export ke `UC_COOKIES_B64` — tidak perlu
menjalankan skrip apa pun. Sudah diuji — header `Cookie` yang keluar ke
`m-intldrive.ucweb.com` berisi cookie tersebut.

`uc_cookie_helper.py` tetap ada sebagai alat bantu opsional untuk lokal (mencetak
base64 + menampilkan cookie apa saja yang terbawa), tapi **bukan langkah wajib**.

Catatan teknis lain:

- Normalisasi menulis hasilnya ke `downloads/bot_temp/uc_cookies.txt`; **file asli
  user tidak diubah** (penting kalau foldernya read-only di container).
- `MozillaCookieJar` **mewajibkan** baris header `# Netscape HTTP Cookie File`.
  Tanpa itu: `LoadError: does not look like a Netscape format cookies file`.
- Baris `#HttpOnly_...` **adalah data cookie**, bukan komentar — jangan dibuang
  saat memproses file. `_normalize_uc_cookie_file()` sudah menanganinya.
- `file/v2/play` tanpa cookie membalas `code 15000` (`joinKeys ... cannot be null`).
  Jadi jangan mengandalkan status code untuk mendeteksi "belum login".
- `save` (alur lama) juga membalas **HTTP 500 `code 15000`** dengan cookie valid
  sekalipun — itulah kenapa jalurnya diganti ke `file/v2/play`.
- Base64 terpotong → `binascii.Error: Incorrect padding`. Bot menangkapnya dan
  lanjut ke preview, tidak crash.

---

## 6. Log kunci saat debug

Cari baris-baris ini di log container:

| Log | Arti |
|---|---|
| `facebook: kena login wall (status=... bytes=...)` | IP server diblok / cookie expired |
| `facebook page ditolak: status=... bytes=...` | Header berubah atau IP diblok |
| `facebook: halaman bertanda video tapi URL video nggak ketemu` | Pola regex di `extract_facebook_video_urls()` berubah |
| `facebook foto via UA bot: 0` | Cookie expired / foto tidak ketemu |
| `getmyfb gagal: status=... trigger=... body='...'` | getmyfb kena captcha / markup berubah |
| `yt-dlp gagal: ...` | yt-dlp tidak bisa akses post |
| `fxtwitter notfound untuk <id>, coba vxtwitter` | **Normal** — fallback aktif |
| `vxtwitter ok untuk <id>` | Fallback berhasil |
| `vxtwitter status 403` | Header salah — jangan pakai UA browser |
| `uc drive play gagal: code=15000` | **Cookie tidak valid/expired** → export ulang |
| `uc drive play gagal: code=<lain>` | `stoken` expired → kirim ulang link |
| `uc full gagal: ...` | File penuh gagal → lanjut preview |
| `uc preview gagal: ...` | Gagal total, tidak ada media |
| `cookie uc drive: N cookie disiapkan (domain .ucweb.com)` | **Normal** — normalisasi berhasil |
| `cookie uc drive: tidak ada cookie ucweb.com di file itu` | Export salah domain |
| `UC_COOKIES_B64 gagal dipakai: Incorrect padding` | Base64 terpotong |

---

## 7. Uji cepat tanpa Telegram

Butuh env dummy supaya `import bot` lolos `_require_env()`.

```bash
# Facebook
API_ID=1 API_HASH=x BOT_TOKEN=x python -c "
import bot
print(bot.fetch_facebook_media_direct('https://www.facebook.com/share/1AHUomHxPE/'))
"

# Twitter
API_ID=1 API_HASH=x BOT_TOKEN=x python -c "
import bot
print(bot.fetch_twitter_media_info('2131302208800981400'))
"

# UC Drive
API_ID=1 API_HASH=x BOT_TOKEN=x python -c "
import bot
info = bot.fetch_uc_drive_info('75a3022012de4')
print(info)
print(bot.fetch_uc_drive_preview(info))
"
```

Hasil yang diharapkan:

- Facebook video → `{'type': 'video', 'play': 'https://...', 'quality': 'HD'}`
- Facebook foto → `{'type': 'photo', 'photos': ['https://scontent...']}`
- Twitter → `{'author': ..., 'items': [{'kind': 'video', 'url': ...}]}`
- UC Drive → `info` berisi `file_name`, `size`, `duration`, `stoken`;
  `fetch_uc_drive_preview` → `{'url': 'https://...', 'duration': 120, ...}`

Kalau `None`, cek log — biasanya IP diblok atau header berubah.
Kalau UC Drive balas `{'error': 'notfound'}` → share ID salah/link mati;
`{'error': 'private'}` → butuh passcode.

### URL uji yang pernah dipakai

| URL | Jenis | Status |
|---|---|---|
| `facebook.com/share/1AHUomHxPE/` | foto | ✅ |
| `facebook.com/share/1Fou8RNKWE/` | foto (kasus login wall) | ✅ setelah fix |
| `facebook.com/share/r/1Lhqvq8Wmc/` | video reel | ✅ |
| `x.com/Nipsado_ked4h/status/2131302208800981400` | video (kasus tombstone) | ✅ setelah fix |
| `uc-share.com/s/75a3022012de4` | video UC Drive | ✅ (preview tanpa cookie) |

---

## 8. Catatan lingkungan

- Dev container **tidak punya ffmpeg** → `generate_thumbnail()` return `None`.
  Ini normal: video tetap terkirim, hanya tanpa thumbnail.
- Dockerfile: `python:3.12-slim` + `ffmpeg` + `mediainfo`.
- `requirements.txt`: requests, tqdm, pymediainfo, telethon, aiohttp, yt-dlp.
- Scraper pihak ketiga (ssstik.io, musicaldown, getmyfb.com) rapuh — markup bisa
  berubah kapan saja.
- TikTok scraping gampang kena rate limit kalau dipakai rame-rame.

---

## 9. Riwayat perbaikan

| Tanggal | Masalah | Perbaikan |
|---|---|---|
| Des 2026 | Facebook gagal total (getmyfb 429 captcha) | Tambah jalur utama `fetch_facebook_media_direct()` — scrape HTML post langsung |
| Des 2026 | `/share/1Fou8RNKWE/` gagal (foto) | Fix 4 bug login wall di `_fb_get_page()` / `signed_out_page()` + fallback UA bot |
| Des 2026 | Tweet baru gagal (`tombstone` fxtwitter) | Tambah fallback `_fetch_twitter_vx()` + `VXTWITTER_HEADERS` (UA non-browser) |
| Des 2026 | Belum ada dukungan UC Drive | Tambah `fetch_uc_drive_media()` + `handle_uc_drive_message()` (preview tanpa cookie, file penuh kalau ada `UC_COOKIES_B64`) |
