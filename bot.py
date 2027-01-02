import os
import re
import html
import json
import time
import base64
import asyncio
import hashlib
import subprocess
import requests
try:
    from curl_cffi import requests as creq
except ImportError:  # Instagram butuh TLS fingerprint browser; tanpa ini IG dilewati
    creq = None
from http.cookiejar import MozillaCookieJar

try:
    import yt_dlp
except ImportError:  # jalur cadangan Facebook; bot tetap jalan tanpa ini
    yt_dlp = None
from aiohttp import web
from telethon import TelegramClient, events
from telethon.errors import FloodWaitError
from telethon.tl.types import DocumentAttributeVideo
from pymediainfo import MediaInfo

import vid_extract as ve

# ==========================================
# KONFIGURASI BOT (WAJIB lewat Environment Variables)
# ==========================================
# Sengaja TIDAK ada nilai default: kredensial tidak boleh ikut ke repo.
# Set di Railway / .env / shell sebelum menjalankan bot.
def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise SystemExit(
            f"[!] Environment variable {name} belum di-set.\n"
            f"    Set dulu, contoh: export {name}=...\n"
            f"    Di Railway: Project -> Variables -> tambah {name}."
        )
    return value


API_ID = int(_require_env("API_ID"))
API_HASH = _require_env("API_HASH")
BOT_TOKEN = _require_env("BOT_TOKEN")
PORT = int(os.getenv("PORT", "8000"))

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
TEMP_DIR = os.path.join(BASE_DIR, "downloads", "bot_temp")
os.makedirs(TEMP_DIR, exist_ok=True)

DEFAULT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
}

# Facebook ngasih halaman versi ringan (og:image) ke UA bot, sering lolos login wall
FACEBOOK_BOT_UA = "TelegramBot (like TwitterBot)"
# Opsional: proxy buat request ke facebook.com, misal "http://user:pass@host:port"
FB_PROXY = os.getenv("FB_PROXY", "").strip()
# Cookie Netscape export dari browser (biar Facebook nggak anggap kita bot / login wall).
# Bisa dari file (FB_COOKIE_FILE / fb_cookies.txt) atau base64 di env (FB_COOKIES_B64).
FB_COOKIE_FILE = os.getenv("FB_COOKIE_FILE", "").strip()
FB_COOKIES_B64 = os.getenv("FB_COOKIES_B64", "").strip()


def get_facebook_cookie_file():
    """Path file cookie Netscape buat facebook.com, atau None kalau nggak ada."""
    if FB_COOKIES_B64:
        target = os.path.join(TEMP_DIR, "fb_cookies.txt")
        if not os.path.exists(target):
            try:
                with open(target, "wb") as f:
                    f.write(base64.b64decode(FB_COOKIES_B64))
                os.chmod(target, 0o600)
            except Exception as e:
                print(f"FB_COOKIES_B64 gagal dipakai: {e}")
                return None
        return target

    candidates = [FB_COOKIE_FILE] if FB_COOKIE_FILE else []
    candidates += [
        os.path.join(BASE_DIR, "fb_cookies.txt"),
        os.path.join(BASE_DIR, "www.facebook.com_cookies.txt"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


# Cookie Instagram (opsional). IG tanpa cookie ngeblok hampir semua akses
# datacenter IP; dengan cookie sessionid scraping GraphQL lebih lancar.
IG_COOKIE_FILE = os.getenv("IG_COOKIE_FILE", "").strip()
IG_COOKIES_B64 = os.getenv("IG_COOKIES_B64", "").strip()


def get_instagram_cookie_file():
    """Path file cookie Netscape buat instagram.com, atau None kalau nggak ada."""
    if IG_COOKIES_B64:
        target = os.path.join(TEMP_DIR, "ig_cookies.txt")
        if not os.path.exists(target):
            try:
                decoded = base64.b64decode(IG_COOKIES_B64)
                # MozillaCookieJar wajib baris header Netscape; hasil export kadang
                # tidak punya header itu, jadi tambahkan sendiri kalau nggak ada.
                if not decoded.lstrip().startswith(b"#"):
                    decoded = b"# Netscape HTTP Cookie File\n" + decoded
                with open(target, "wb") as f:
                    f.write(decoded)
                os.chmod(target, 0o600)
            except Exception as e:
                print(f"IG_COOKIES_B64 gagal dipakai: {e}")
                return None
        return target

    candidates = [IG_COOKIE_FILE] if IG_COOKIE_FILE else []
    candidates += [
        os.path.join(BASE_DIR, "ig_cookies.txt"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            return path
    return None


# Cookie UC Drive (opsional). Tanpa cookie bot cuma dapat preview 120 detik;
# dengan cookie bisa ambil file asli lewat alur save -> file/download.
UC_COOKIE_FILE = os.getenv("UC_COOKIE_FILE", "").strip()
UC_COOKIES_B64 = os.getenv("UC_COOKIES_B64", "").strip()


def _normalize_uc_cookie_file(src, dest):
    """Tulis ulang cookie ucweb.com dari `src` ke `dest` dengan domain .ucweb.com.

    Bot memanggil API di m-intldrive.ucweb.com, sedangkan user login di
    drive.ucweb.com. Cookie hasil export biasanya host-only (tanpa titik di
    depan) atau discope ke .drive.ucweb.com — dua-duanya TIDAK dikirim ke host
    API, sehingga `save` dibalas code 15000 ("inner error") dan bot cuma dapat
    preview. Melebarkan domain ke .ucweb.com membuat cookie ikut terkirim.

    Return True kalau `dest` berisi cookie yang siap dipakai.
    """
    try:
        with open(src, "r", encoding="utf-8", errors="replace") as f:
            lines = f.read().splitlines()
    except OSError as e:
        print(f"cookie uc drive gagal dibaca: {e}")
        return False

    out = ["# Netscape HTTP Cookie File"]
    kept = 0
    for line in lines:
        if not line.strip():
            continue
        # Baris komentar biasa dilewati, tapi #HttpOnly_ itu DATA cookie.
        if line.startswith("#") and not line.startswith("#HttpOnly_"):
            continue
        http_only = line.startswith("#HttpOnly_")
        raw = line[len("#HttpOnly_"):] if http_only else line
        parts = raw.split("\t")
        if len(parts) != 7:
            continue
        if "ucweb.com" not in parts[0]:
            continue
        parts[0] = ".ucweb.com"
        parts[1] = "TRUE"
        row = "\t".join(parts)
        out.append(f"#HttpOnly_{row}" if http_only else row)
        kept += 1

    if not kept:
        print("cookie uc drive: tidak ada cookie ucweb.com di file itu")
        return False

    try:
        with open(dest, "w", encoding="utf-8") as f:
            f.write("\n".join(out) + "\n")
        os.chmod(dest, 0o600)
    except OSError as e:
        print(f"cookie uc drive gagal ditulis: {e}")
        return False

    print(f"cookie uc drive: {kept} cookie disiapkan (domain .ucweb.com)")
    return True


def get_uc_cookie_file():
    """Path file cookie Netscape buat ucweb.com, atau None kalau nggak ada."""
    if UC_COOKIES_B64:
        raw_path = os.path.join(TEMP_DIR, "uc_cookies_raw.txt")
        target = os.path.join(TEMP_DIR, "uc_cookies.txt")
        if not os.path.exists(target):
            try:
                with open(raw_path, "wb") as f:
                    f.write(base64.b64decode(UC_COOKIES_B64))
                os.chmod(raw_path, 0o600)
            except Exception as e:
                print(f"UC_COOKIES_B64 gagal dipakai: {e}")
                return None
            if not _normalize_uc_cookie_file(raw_path, target):
                return None
            try:
                os.remove(raw_path)
            except OSError:
                pass
        return target

    candidates = [UC_COOKIE_FILE] if UC_COOKIE_FILE else []
    candidates += [
        os.path.join(BASE_DIR, "uc_cookies.txt"),
        os.path.join(BASE_DIR, "ucweb_cookies.txt"),
        os.path.join(BASE_DIR, "drive.ucweb.com_cookies.txt"),
    ]
    for path in candidates:
        if path and os.path.exists(path):
            # Salin hasil normalisasi ke TEMP_DIR supaya file asli user tidak
            # diubah dan tetap jalan walau foldernya read-only.
            target = os.path.join(TEMP_DIR, "uc_cookies.txt")
            if _normalize_uc_cookie_file(path, target):
                return target
            return path
    return None

client = TelegramClient(os.path.join(BASE_DIR, "bot_session"), API_ID, API_HASH)


# ==========================================
# DUMMY HTTP SERVER (UNTUK HEALTH CHECK KOYEB)
# ==========================================
async def start_healthcheck_server():
    """Server HTTP ringan agar platform Cloud seperti Koyeb/Render mendeteksi bot aktif."""
    async def handle_ping(request):
        return web.json_response({
            "status": "healthy",
            "bot": "NgunduhMantuh_bot",
            "message": "Bot TikTok, Facebook & X Downloader is running"
        })

    app = web.Application()
    app.router.add_get("/", handle_ping)
    app.router.add_get("/health", handle_ping)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    print(f"🌐 Health check HTTP server aktif di port {PORT}")


# ==========================================
# HELPER SCRAPER TIKTOK
# ==========================================
def resolve_tiktok_url(url):
    """Mengikuti redirect URL pendek (vt.tiktok.com atau vm.tiktok.com)."""
    url = url.strip()
    if "vt.tiktok.com" in url or "vm.tiktok.com" in url:
        try:
            r = requests.get(url, headers=DEFAULT_HEADERS, allow_redirects=True, timeout=10)
            return r.url
        except Exception:
            return url
    return url


def extract_media_id(url):
    """Mengekstrak ID postingan dari URL."""
    m = re.search(r'/(?:video|photo)/(\d+)', url)
    if m:
        return m.group(1)
    m = re.search(r'/(\d{15,25})', url)
    if m:
        return m.group(1)
    cleaned = re.sub(r'\W+', '', url)
    return cleaned[-12:] if cleaned else "media"


def get_data_ssstik(url, media_id):
    """Scraper ssstik.io untuk video atau foto."""
    try:
        s = requests.Session()
        s.headers.update(DEFAULT_HEADERS)
        s.get("https://ssstik.io/en", timeout=10)
        res = s.post(
            "https://ssstik.io/abc?url=dl",
            data={"id": url, "locale": "en", "tt": "0"},
            timeout=15
        )
        html = res.text

        # Cek apakah postingan foto/carousel
        img_links = re.findall(r'href=[\x22\x27](https://tikcdn\.io/ssstik/aHR0[^\x22\x27]+)[\x22\x27]', html)
        if img_links:
            return {"id": media_id, "images": img_links, "type": "photo"}

        # Cek apakah video
        video_links = [
            l for l in re.findall(r'href=[\x22\x27](https://tikcdn\.io/ssstik/[^\x22\x27]+)[\x22\x27]', html)
            if "/m/" not in l
        ]
        if video_links:
            return {"id": media_id, "play": video_links[0], "type": "video"}
    except Exception:
        pass
    return None


def get_data_musicaldown(url, media_id):
    """Fallback scraper musicaldown.com."""
    try:
        s = requests.Session()
        s.headers.update(DEFAULT_HEADERS)
        r = s.get("https://musicaldown.com/en", timeout=10)
        inputs = dict(re.findall(r'<input[^>]*name=[\x22\x27]([^\x22\x27]+)[\x22\x27][^>]*value=[\x22\x27]([^\x22\x27]*)[\x22\x27]', r.text))
        post_data = inputs.copy()
        for name in re.findall(r'<input[^>]*name=[\x22\x27]([^\x22\x27]+)[\x22\x27]', r.text):
            if name not in post_data:
                post_data[name] = url
        r_post = s.post(
            "https://musicaldown.com/download",
            data=post_data,
            headers={**DEFAULT_HEADERS, "Referer": "https://musicaldown.com/en"},
            timeout=15
        )
        links = [l for l in re.findall(r'href=[\x22\x27](https?://[^\s\x22\x27]+)[\x22\x27]', r_post.text) if "muscdn.app" in l]
        if links:
            return {"id": media_id, "play": links[0], "type": "video"}
    except Exception:
        pass
    return None


def fetch_tiktok_media_info(url):
    """Mengambil informasi media menggunakan multi-backend scraper."""
    resolved_url = resolve_tiktok_url(url)
    media_id = extract_media_id(resolved_url)

    # Coba SSSTik
    data = get_data_ssstik(url, media_id)
    if not data and resolved_url != url:
        data = get_data_ssstik(resolved_url, media_id)
    if data:
        return data

    # Fallback MusicalDown
    data = get_data_musicaldown(url, media_id)
    if not data and resolved_url != url:
        data = get_data_musicaldown(resolved_url, media_id)
    if data:
        return data

    return None


def download_binary(url, dest_path, referer="https://www.tiktok.com/"):
    """Mendownload file binary ke path lokal (retry kalau koneksi direset)."""
    headers = {**DEFAULT_HEADERS, "Referer": referer}
    for attempt in range(3):
        try:
            r = requests.get(url, headers=headers, stream=True, timeout=60)
            if r.status_code != 200:
                print(f"download status {r.status_code} (percobaan {attempt + 1})")
                return False
            with open(dest_path, "wb") as f:
                for chunk in r.iter_content(chunk_size=128 * 1024):
                    if chunk:
                        f.write(chunk)
            return True
        except requests.RequestException as e:
            print(f"download error (percobaan {attempt + 1}): {e}")
            time.sleep(2)
    return False


def get_video_metadata(file_path):
    """Mendapatkan metadata durasi, lebar, dan tinggi video."""
    try:
        media_info = MediaInfo.parse(file_path)
        for track in media_info.tracks:
            if track.track_type == "Video":
                duration = int(track.duration / 1000) if track.duration else 0
                width = track.width if track.width else 0
                height = track.height if track.height else 0
                return duration, width, height
    except Exception:
        pass
    return 0, 0, 0


def generate_thumbnail(video_path):
    """Membuat thumbnail video dengan ffmpeg."""
    thumb_path = video_path + "_thumb.jpg"
    command = [
        "ffmpeg",
        "-y",
        "-ss", "00:00:02",
        "-i", video_path,
        "-vframes", "1",
        "-q:v", "2",
        thumb_path
    ]
    try:
        subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
        if os.path.exists(thumb_path) and os.path.getsize(thumb_path) > 0:
            return thumb_path
    except Exception:
        pass
    return None


# ==========================================
# HELPER FACEBOOK / REELS (getmyfb.com)
# ==========================================
FACEBOOK_URL_PATTERN = r'https?://(?:[a-zA-Z0-9_-]+\.)*(?:facebook\.com|fb\.watch|fb\.me)/\S+'
# Cuma url yang kelihatan postingan media — biar link profil murni nggak bikin bot nyahut
FACEBOOK_MEDIA_HINTS = (
    '/reel/', '/reels/', '/share/', '/videos/', '/video.php', '/watch', '/v/',
    '/posts/', '/permalink.php', '/story.php', '/photo.php', '/photos/',
    'fb.watch/', 'fb.me/',
)
GETMYFB_URL = "https://getmyfb.com/process"
GETMYFB_HEADERS = {
    **DEFAULT_HEADERS,
    "Accept": "*/*",
    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
    "HX-Request": "true",
    "HX-Target": "target",
    "HX-Current-URL": "https://getmyfb.com/",
    "Origin": "https://getmyfb.com",
    "Referer": "https://getmyfb.com/",
}


def is_facebook_media_url(url):
    """True kalau URL Facebook kelihatan video/reel (bukan link profil/foto)."""
    lowered = url.lower()
    return any(hint in lowered for hint in FACEBOOK_MEDIA_HINTS)


def extract_facebook_media_id(url):
    """Ambil ID postingan Facebook dari URL (reel, video, atau share link)."""
    for pattern in (r'/(?:reel|videos?)/(\d{6,})', r'[?&]v=(\d{6,})', r'/share/r/([A-Za-z0-9_-]+)'):
        match = re.search(pattern, url)
        if match:
            return match.group(1)
    return hashlib.md5(url.split('?')[0].encode()).hexdigest()[:12]


def parse_getmyfb_html(page):
    """Ambil link download dari HTML hasil getmyfb.com: video (HD/SD) atau foto."""
    links = {}
    has_photo = False
    for block in re.findall(r'<li class="results-list-item">(.*?)</li>', page, re.S):
        label = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', block)).strip().lower()
        href = re.search(r'href=["\']([^"\']+)["\']', block)
        if not href:
            continue
        if label.startswith('720') or '(hd)' in label:
            links.setdefault('hd', href.group(1))
        elif label.startswith('360') or '(sd)' in label:
            links.setdefault('sd', href.group(1))
        elif 'photo' in label or 'foto' in label:
            has_photo = True  # link foto getmyfb cuma placeholder kecil, kita scrape sendiri
    thumb = re.search(r'<img class="results-item-image"\s+src=["\']([^"\']+)["\']', page)
    return links, (thumb.group(1) if thumb else None), has_photo


def fetch_facebook_media_info(url):
    """Scrape getmyfb.com untuk dapat link video HD/SD. Return None kalau gagal."""
    media_id = extract_facebook_media_id(url)
    session = requests.Session()
    session.headers.update(DEFAULT_HEADERS)
    for attempt in range(3):
        try:
            session.get("https://getmyfb.com/", timeout=15)
            res = session.post(
                GETMYFB_URL,
                data={"id": url, "locale": "en"},
                headers=GETMYFB_HEADERS,
                timeout=30
            )
            if '"rate_limit"' in res.text:
                print(f"getmyfb rate limit (percobaan {attempt + 1}), tunggu dulu")
                time.sleep(4 * (attempt + 1))
                continue
            links, thumb_url, has_photo = parse_getmyfb_html(res.text)
            if links.get('hd') or links.get('sd'):
                return {
                    "id": media_id,
                    "type": "video",
                    "play": links.get('hd') or links.get('sd'),
                    "quality": "HD" if links.get('hd') else "SD",
                    "thumb_url": thumb_url,
                }
            if has_photo:
                return {"id": media_id, "kind": "photo"}
            # Server kasih sinyal lewat header hx-trigger kalau link gagal/privat
            trigger = (res.headers.get("hx-trigger") or "").lower()
            snippet = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', res.text)).strip()[:160]
            print(f"getmyfb gagal (percobaan {attempt + 1}): status={res.status_code} "
                  f"trigger={trigger or '-'} body='{snippet}'")
            if "private" in trigger:
                return {"error": "private"}
            if "fail" in trigger:
                return {"error": "fail"}
        except requests.RequestException as e:
            print(f"getmyfb error (percobaan {attempt + 1}): {e}")
    return None


def download_facebook_via_ytdlp(url, dest_dir, base_name):
    """Jalur cadangan: download langsung dari facebook.com pakai yt-dlp."""
    if yt_dlp is None:
        print("yt-dlp nggak terpasang, jalur cadangan dilewati")
        return None

    opts = {
        "format": "hd/bv*+ba/b",
        "format_sort": ["res:1080"],
        "outtmpl": os.path.join(dest_dir, base_name + ".%(ext)s"),
        "merge_output_format": "mp4",
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "nocheckcertificate": True,
        "retries": 2,
        "socket_timeout": 30,
    }
    cookie_file = get_facebook_cookie_file()
    if cookie_file:
        opts["cookiefile"] = cookie_file
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            path = ydl.prepare_filename(info)
            if not os.path.exists(path):
                # setelah merge, ekstensinya bisa berubah
                base = os.path.splitext(path)[0]
                for ext in ('.mp4', '.mkv', '.webm'):
                    if os.path.exists(base + ext):
                        path = base + ext
                        break
            if os.path.exists(path):
                print(f"yt-dlp ok: {os.path.basename(path)} ({info.get('height')}p)")
                return path, info.get("height")
            print(f"yt-dlp selesai tapi file nggak ketemu: {path}")
    except Exception as e:
        print(f"yt-dlp gagal: {e}")
    return None


FACEBOOK_PAGE_HEADERS = {
    **DEFAULT_HEADERS,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Sec-Fetch-Dest": "document",
    "Sec-Fetch-Mode": "navigate",
    "Sec-Fetch-Site": "none",
    "Upgrade-Insecure-Requests": "1",
}


def _fb_get_page(url, headers, tries=2):
    """GET halaman Facebook pakai header tertentu. Return HTML atau None."""
    session = requests.Session()
    session.headers.update(headers)
    if FB_PROXY:
        session.proxies = {"http": FB_PROXY, "https": FB_PROXY}
    cookie_file = get_facebook_cookie_file()
    if cookie_file:
        jar = MozillaCookieJar(cookie_file)
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
            session.cookies.update(jar)
        except Exception as e:
            print(f"cookie facebook gagal dimuat: {e}")
    try:
        session.get("https://www.facebook.com/", timeout=20)  # ambil cookie dulu
    except requests.RequestException:
        pass  # cookie cuma pelengkap, lanjut aja

    for attempt in range(tries):
        try:
            res = session.get(url, timeout=30, allow_redirects=True)
            body = res.text
            lowered = body[:200000].lower()
            if "isn't available" in lowered or "is not available" in lowered:
                print("facebook: postingan nggak tersedia (privat / sudah dihapus)")
                return None
            # Cek login wall DULU: halaman login bisa 400 KB, jadi jangan lolos
            # hanya karena ukurannya besar.
            if signed_out_page(body):
                hint = " — cookie mungkin expired, export ulang" if cookie_file else ""
                print(f"facebook: kena login wall (status={res.status_code} "
                      f"bytes={len(body)}){hint}")
                return None
            if res.status_code == 200:
                if len(body) >= 5000:
                    return body
                # Halaman ringan (UA bot) cuma ~1-2 KB tapi berisi og:image/og:video
                # yang justru data yang kita butuhkan — jangan dibuang.
                if 'og:image' in body or 'og:video' in body:
                    return body
            hint = ""
            if cookie_file and "log" in lowered[:2000]:
                hint = " — cookie mungkin expired, export ulang"
            print(f"facebook page ditolak: status={res.status_code} bytes={len(body)} "
                  f"(kemungkinan login wall / blokir IP){hint}")
            if res.status_code in (400, 404, 410):
                # 400 = Facebook menolak request ini; ulang biasanya hasilnya sama
                return None
        except requests.RequestException as e:
            print(f"facebook page error (percobaan {attempt + 1}): {e}")
        time.sleep(2)
    return None


def find_facebook_post_id(page, url):
    """Cari ID numerik postingan dari halaman / URL."""
    ids = re.findall(r'story_fbid=(\d{8,})', page)
    og = re.search(r'property="og:url"[^>]*content="([^"]*)"', page)
    if og:
        ids += re.findall(r'\d{8,}', html.unescape(og.group(1)))
    ids += re.findall(r'\d{8,}', url or '')
    unique = []
    for pid in ids:
        if pid not in unique:
            unique.append(pid)
    return unique


def _find_story_object(node, post_id):
    """Cari object JSON yang punya post_id + attachments (data postingan)."""
    if isinstance(node, dict):
        value = node.get('post_id') or node.get('story_fbid')
        if str(value) == post_id and isinstance(node.get('attachments'), list):
            return node
        for child in node.values():
            if isinstance(child, (dict, list)):
                found = _find_story_object(child, post_id)
                if found is not None:
                    return found
    elif isinstance(node, list):
        for child in node:
            found = _find_story_object(child, post_id)
            if found is not None:
                return found
    return None


def _photos_from_attachments(attachments):
    """Ambil URL foto dari struktur attachments Facebook."""
    uris = []
    for att in attachments:
        if not isinstance(att, dict):
            continue
        style = ((att.get('styles') or {}).get('attachment') or {})
        nodes = ((style.get('all_subattachments') or {}).get('nodes')) or []
        if nodes:
            for node in nodes:
                media = (node or {}).get('media') or {}
                uri = (media.get('image') or {}).get('uri')
                if isinstance(uri, str) and 'scontent' in uri:
                    uris.append(uri)
        else:
            media = att.get('media') or style.get('media') or {}
            uri = (media.get('image') or {}).get('uri')
            if isinstance(uri, str) and 'scontent' in uri:
                uris.append(uri)
    return uris


def signed_out_page(page):
    """True kalau yang balik ternyata halaman login Facebook (cookie expired / IP diblok)."""
    head = page[:300000].lower()
    if 'name="email"' in head and ('log in' in head or 'login' in head):
        return True
    # Halaman login Facebook judulnya "Log in to Facebook" (bukan "Log into Facebook").
    # Tag <title> bisa muncul jauh di dalam dokumen (~67 KB), jadi jangan dibatasi window kecil.
    title = re.search(r'<title[^>]*>(.*?)</title>', page, re.S | re.I)
    if title and 'log in to facebook' in title.group(1).lower():
        return True
    return False


def _parse_facebook_photos(page, url=None, limit=10):
    """Ambil URL foto milik postingan (bukan gambar lain yang nempel di halaman)."""
    ids = find_facebook_post_id(page, url)
    blobs = re.findall(r'<script type="application/json"[^>]*>(.*?)</script>', page, re.S)
    for post_id in ids:
        for blob in blobs:
            if post_id not in blob:
                continue
            try:
                data = json.loads(blob)
            except ValueError:
                continue
            story = _find_story_object(data, post_id)
            if story is None:
                continue
            uris = _photos_from_attachments(story['attachments'])
            if not uris:
                continue
            unique, seen = [], set()
            for uri in uris:
                key = re.search(r'/(\d+_\d+_\d+)_n\.jpg', uri)
                marker = key.group(1) if key else uri
                if marker in seen:
                    continue
                seen.add(marker)
                # buang parameter ctp -> dapat ukuran asli, bukan versi kecil
                unique.append(re.sub(r'[&?]ctp=[^&]*', '', uri))
            return unique[:limit]

    # postingan nggak ada di halaman (login wall / sudah dihapus) -> jangan asal ambil og:image
    if ids and not any(pid in page for pid in ids):
        print("facebook: id postingan nggak ketemu di halaman (login wall / post nggak tersedia)")
        return []

    # cadangan: foto pertama dari og:image (aman, nggak ikut gambar lain)
    if signed_out_page(page):
        return []
    og = re.search(r'property="og:image"[^>]*content="([^"]*)"', page)
    if og:
        return [re.sub(r'[&?]ctp=[^&]*', '', html.unescape(og.group(1)))]
    return []


def fetch_facebook_photos(url, limit=10):
    """Scrape halaman post Facebook buat ambil foto asli (termasuk carousel)."""
    # Jalur 1: header browser lengkap (pakai cookie kalau ada) -> carousel lengkap
    page = _fb_get_page(url, FACEBOOK_PAGE_HEADERS)
    photos = _parse_facebook_photos(page, url, limit) if page else []
    print(f"facebook foto ketemu: {len(photos)}")

    # Jalur 2: UA bot. Facebook kasih versi ringan yang lolos dari login wall
    # (biasanya cuma foto pertama, tapi lumayan daripada gagal total di IP datacenter)
    if not photos:
        bot_headers = {**DEFAULT_HEADERS, "User-Agent": FACEBOOK_BOT_UA}
        page = _fb_get_page(url, bot_headers)
        photos = _parse_facebook_photos(page, url, limit) if page else []
        print(f"facebook foto via UA bot: {len(photos)}")

    return photos


def _unescape_fb_url(raw):
    """Bersihkan URL yang di-escape JSON di dalam HTML Facebook."""
    url = raw.replace('\\/', '/').replace('\\u0025', '%').replace('&amp;', '&')
    return html.unescape(url)


def extract_facebook_video_urls(page):
    """Ambil URL video langsung (HD/SD) dari HTML halaman post Facebook."""
    patterns = (
        (r'"browser_native_hd_url":"([^"]+)"', "HD"),
        (r'"playable_url_quality_hd":"([^"]+)"', "HD"),
        (r'"browser_native_sd_url":"([^"]+)"', "SD"),
        (r'"playable_url":"([^"]+)"', "SD"),
    )
    for pattern, quality in patterns:
        match = re.search(pattern, page)
        if not match:
            continue
        url = _unescape_fb_url(match.group(1))
        if url.startswith("http"):
            return {"url": url, "quality": quality}
    return None


def page_is_video_post(page):
    """True kalau HTML halaman menandakan postingan video (bukan foto)."""
    return ('"__typename":"Video"' in page or '"is_video":true' in page
            or 'browser_native_hd_url' in page or 'playable_url' in page)


def fetch_facebook_media_direct(url, limit=10):
    """Scrape halaman post Facebook langsung (tanpa layanan pihak ketiga).

    Return dict:
      {"type": "video", "play": <url>, "quality": "HD"/"SD"}
      {"type": "photo", "photos": [url, ...]}
      None kalau gagal
    """
    page = _fb_get_page(url, FACEBOOK_PAGE_HEADERS)
    if page:
        video = extract_facebook_video_urls(page)
        if video:
            return {"type": "video", "play": video["url"], "quality": video["quality"]}

        if page_is_video_post(page):
            print("facebook: halaman bertanda video tapi URL video nggak ketemu (mungkin perlu login)")
            return None

        photos = _parse_facebook_photos(page, url, limit)
        if photos:
            return {"type": "photo", "photos": photos}

    # Halaman browser penuh diblok login wall, tapi UA bot biasanya dapat halaman
    # ringan (~1-2 KB) yang masih menyimpan og:image / og:video postingan.
    bot_headers = {**DEFAULT_HEADERS, "User-Agent": FACEBOOK_BOT_UA}
    page = _fb_get_page(url, bot_headers)
    if not page:
        return None

    video = extract_facebook_video_urls(page)
    if video:
        return {"type": "video", "play": video["url"], "quality": video["quality"]}

    photos = _parse_facebook_photos(page, url, limit)
    if photos:
        return {"type": "photo", "photos": photos}
    return None


# ==========================================
# HELPER X / TWITTER (api.fxtwitter.com + api.vxtwitter.com)
# ==========================================
TWITTER_URL_PATTERN = r'https?://(?:www\.|mobile\.|m\.)?(?:twitter\.com|x\.com)/\S+'
FXTWITTER_API = "https://api.fxtwitter.com/status/{tweet_id}"
# Cadangan: fxtwitter sering balas tombstone/404 untuk tweet baru atau yang
# dibatasi, padahal vxtwitter masih bisa mengambilnya.
VXTWITTER_API = "https://api.vxtwitter.com/status/{tweet_id}"
# vxtwitter dilindungi Cloudflare dan justru MEMBLOKIR UA browser (403),
# tapi meloloskan UA non-browser. Jangan pakai DEFAULT_HEADERS di sini.
VXTWITTER_HEADERS = {"User-Agent": "curl/8.5.0", "Accept": "application/json"}


def extract_tweet_id(url):
    """Ambil ID status dari URL Twitter/X. None kalau bukan link status."""
    match = re.search(r'/(?:status|statuses)/(\d{5,})', url or '')
    return match.group(1) if match else None


def pick_best_twitter_variant(variants):
    """Pilih MP4 bitrate tertinggi dari daftar variant."""
    mp4s = [
        v for v in (variants or [])
        if isinstance(v, dict) and 'mp4' in str(v.get('content_type', ''))
        and isinstance(v.get('url'), str)
    ]
    if not mp4s:
        return None
    return max(mp4s, key=lambda v: int(v.get('bitrate') or 0))


def _norm_twitter_photo_url(photo_url):
    """Paksa URL foto Twitter ke resolusi asli (name=orig)."""
    if not photo_url:
        return None
    if re.search(r'[?&]name=', photo_url):
        return re.sub(r'([?&])name=[A-Za-z0-9]+', r'\1name=orig', photo_url)
    return photo_url + ('&' if '?' in photo_url else '?') + 'name=orig'


def _fetch_twitter_fx(tweet_id):
    """Ambil media tweet via fxtwitter. Return dict ternormalisasi / {'error': ...} / None."""
    payload = None
    for attempt in range(2):
        try:
            res = requests.get(
                FXTWITTER_API.format(tweet_id=tweet_id),
                headers=DEFAULT_HEADERS,
                timeout=30
            )
        except requests.RequestException as e:
            print(f"fxtwitter error (percobaan {attempt + 1}): {e}")
            time.sleep(2)
            continue

        if res.status_code == 404:
            return {"error": "notfound"}
        if res.status_code != 200:
            print(f"fxtwitter status {res.status_code}: {res.text[:160]}")
            time.sleep(2)
            continue

        try:
            payload = res.json()
        except ValueError:
            # fxtwitter balas halaman HTML (bukan JSON) untuk ID yang tidak valid.
            # Percobaan ulang nggak akan mengubah hasil, jadi langsung berhenti.
            print(f"fxtwitter balas bukan JSON (status {res.status_code}), anggap notfound")
            return {"error": "notfound"}
        break

    if payload is None:
        return None

    tweet = payload.get("tweet") or {}
    if not tweet:
        return {"error": "notfound"}

    media = tweet.get("media") or {}

    def _video_item(video):
        if not isinstance(video, dict):
            return None
        if video.get("type") == "gif":
            gif_url = video.get("url")
            if not gif_url:
                return None
            return {"kind": "video", "url": gif_url, "is_gif": True, "duration": 0, "width": 0, "height": 0}
        best = pick_best_twitter_variant(video.get("variants"))
        if not best:
            return None
        return {
            "kind": "video",
            "url": best["url"],
            "width": video.get("width") or 0,
            "height": video.get("height") or 0,
            "duration": int(video.get("duration") or 0),
            "is_gif": False,
        }

    # Pakai media.all kalau ada supaya urutan campuran (video+foto) ikut urutan tweet.
    raw_items = media.get("all")
    if not isinstance(raw_items, list) or not raw_items:
        raw_items = []
        for v in (media.get("videos") or []):
            raw_items.append(v)
        for p in (media.get("photos") or []):
            raw_items.append({"type": "photo", **p} if isinstance(p, dict) else p)

    items = []
    seen_urls = set()
    for raw in raw_items:
        if not isinstance(raw, dict):
            continue
        mtype = raw.get("type")
        item = None
        if mtype in ("video", "gif"):
            item = _video_item(raw)
        elif mtype == "photo":
            purl = _norm_twitter_photo_url(raw.get("url"))
            if purl:
                item = {"kind": "photo", "url": purl}
        if not item:
            continue
        url = item.get("url")
        if not url or url in seen_urls:
            continue
        seen_urls.add(url)
        items.append(item)

    videos = [i for i in items if i["kind"] == "video"]
    photos = [i["url"] for i in items if i["kind"] == "photo"]

    return {
        "id": tweet_id,
        "author": (tweet.get("author") or {}).get("screen_name") or "",
        "text": (tweet.get("text") or "").strip(),
        "created_at": tweet.get("created_at") or "",
        "videos": videos,
        "photos": photos,
        "items": items,
    }


def _fetch_twitter_vx(tweet_id):
    """Cadangan: ambil media tweet via vxtwitter (struktur JSON berbeda)."""
    try:
        res = requests.get(
            VXTWITTER_API.format(tweet_id=tweet_id),
            headers=VXTWITTER_HEADERS,
            timeout=30
        )
    except requests.RequestException as e:
        print(f"vxtwitter error: {e}")
        return None

    if res.status_code == 404:
        return {"error": "notfound"}
    if res.status_code != 200:
        print(f"vxtwitter status {res.status_code}: {res.text[:160]}")
        return None

    try:
        payload = res.json()
    except ValueError:
        print(f"vxtwitter balas bukan JSON: {res.text[:160]}")
        return None

    if not isinstance(payload, dict) or not payload.get("tweetID"):
        return {"error": "notfound"}

    items = []
    seen_urls = set()
    for media in (payload.get("media_extended") or []):
        if not isinstance(media, dict):
            continue
        mtype = media.get("type")
        url = media.get("url")
        if not url or url in seen_urls:
            continue
        if mtype == "video":
            size = media.get("size") or {}
            items.append({
                "kind": "video",
                "url": url,
                "width": size.get("width") or 0,
                "height": size.get("height") or 0,
                "duration": int((media.get("duration_millis") or 0) / 1000),
                "is_gif": False,
            })
        elif mtype == "gif":
            items.append({
                "kind": "video", "url": url, "is_gif": True,
                "duration": 0, "width": 0, "height": 0,
            })
        elif mtype == "image":
            purl = _norm_twitter_photo_url(url)
            if purl:
                items.append({"kind": "photo", "url": purl})
            else:
                continue
        else:
            continue
        seen_urls.add(url)

    return {
        "id": tweet_id,
        "author": payload.get("user_screen_name") or "",
        "text": (payload.get("text") or "").strip(),
        "created_at": payload.get("date") or "",
        "videos": [i for i in items if i["kind"] == "video"],
        "photos": [i["url"] for i in items if i["kind"] == "photo"],
        "items": items,
    }


def fetch_twitter_media_info(tweet_id):
    """Ambil media tweet. Coba fxtwitter dulu, lalu vxtwitter kalau gagal.

    Return dict {'videos': [...], 'photos': [...], 'items': [...]} atau {'error': ...}.
    """
    data = _fetch_twitter_fx(tweet_id)
    if data and not data.get("error"):
        return data

    # fxtwitter balas 404/tombstone untuk tweet baru atau yang dibatasi,
    # padahal vxtwitter masih bisa mengambilnya.
    if data and data.get("error") == "notfound":
        print(f"fxtwitter notfound untuk {tweet_id}, coba vxtwitter")
    fallback = _fetch_twitter_vx(tweet_id)
    if fallback and not fallback.get("error"):
        print(f"vxtwitter ok untuk {tweet_id}")
        return fallback
    return data or fallback


# ==========================================
# ==========================================
# HELPER INSTAGRAM (graphql + curl_cffi impersonate chrome)
# ==========================================
IG_SHORTCODE_PATTERN = r'https?://(?:www\.|mobile\.|m\.)?instagram\.com/(?:p|reel|tv)/([A-Za-z0-9_-]+)'
IG_URL_PATTERN = r'https?://(?:www\.|mobile\.|m\.)?instagram\.com/(?:p|reel|tv)/[A-Za-z0-9_-]+/\S*'
IG_LSD_DOC_ID = "27130156389949648"
IG_ENCODING_CHARS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_'

def _ig_shortcode_to_pk(sc):
    n = 0
    for ch in sc:
        n = n * 64 + IG_ENCODING_CHARS.index(ch)
    return n

def _ig_extract_shortcode(url):
    m = re.search(r'/(?:p|reel|tv)/([A-Za-z0-9_-]+)', url or '')
    return m.group(1) if m else None

def _ig_best_image(candidates):
    if not isinstance(candidates, list) or not candidates:
        return None
    best = max(candidates, key=lambda c: (c.get('width') or 0, c.get('height') or 0))
    u = best.get('url')
    return u if isinstance(u, str) else None

def fetch_instagram_media_info(url):
    """Ambil media IG lewat GraphQL. Return dict {'type': 'video'/'photo', ...} atau None."""
    if creq is None:
        print("curl_cffi nggak terpasang, IG dilewati")
        return None
    sc = _ig_extract_shortcode(url)
    if not sc:
        return None

    session = creq.Session(impersonate="chrome")
    session.headers.update({
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "X-IG-App-ID": "936619743392459",
        "X-ASBD-ID": "359341",
        "X-IG-WWW-Claim": "0",
        "Origin": "https://www.instagram.com",
        "Referer": "https://www.instagram.com/",
    })
    cookie_file = get_instagram_cookie_file()
    if cookie_file:
        try:
            jar = MozillaCookieJar(cookie_file)
            jar.load(ignore_discard=True, ignore_expires=True)
            for c in jar:
                session.cookies.set(c.name, c.value, domain=c.domain)
        except Exception as e:
            print(f"cookie ig gagal dimuat: {e}")

    try:
        r = session.get("https://www.instagram.com/", timeout=25)
    except Exception as e:
        print(f"ig homepage error: {e}")
        return None
    m = re.search(r'\["LSD",\[\],\{"token":"([^"]+)"', r.text or '')
    lsd = m.group(1) if m else ""
    csrf = session.cookies.get("csrftoken", "") or ""

    try:
        r2 = session.post(
            "https://www.instagram.com/api/graphql",
            data={
                "lsd": lsd,
                "fb_api_caller_class": "RelayModern",
                "fb_api_req_friendly_name": "PolarisLoggedOutDesktopWWWPostRootContentQuery",
                "server_timestamps": "true",
                "variables": json.dumps({"media_id": str(_ig_shortcode_to_pk(sc))}, separators=(",", ":")),
                "doc_id": IG_LSD_DOC_ID,
            },
            headers={
                "X-FB-Friendly-Name": "PolarisLoggedOutDesktopWWWPostRootContentQuery",
                "X-CSRFToken": csrf,
                "X-FB-LSD": lsd,
                "X-Requested-With": "XMLHttpRequest",
                "Referer": f"https://www.instagram.com/p/{sc}/",
            },
            timeout=25,
        )
    except Exception as e:
        print(f"ig graphql error: {e}")
        return None

    try:
        payload = r2.json()
    except ValueError:
        print(f"ig graphql bukan JSON: {r2.text[:160]}")
        return None

    med = (payload.get("data") or {}).get("xig_polaris_media") or {}
    med = med.get("if_not_gated_logged_out") or med
    if not isinstance(med, dict) or not med:
        print("ig graphql: media nggak ketemu (mungkin privat/login)")
        return None

    media_type = med.get("media_type")
    caption = med.get("caption")
    if isinstance(caption, dict):
        caption = caption.get("text")
    caption = (caption or "").strip()

    # Carousel
    carousel = med.get("carousel_media")
    if isinstance(carousel, list) and carousel:
        photos = []
        videos = []
        for item in carousel:
            if not isinstance(item, dict):
                continue
            if item.get("media_type") == 2 and item.get("video_versions"):
                vv = item["video_versions"]
                best = max(vv, key=lambda v: int(v.get("width") or 0) * int(v.get("height") or 0))
                if isinstance(best.get("url"), str):
                    videos.append(best["url"])
            else:
                u = _ig_best_image((item.get("image_versions2") or {}).get("candidates"))
                if u:
                    photos.append(u)
        if videos and not photos:
            return {"id": sc, "type": "video", "play": videos[0], "videos": videos, "caption": caption}
        if photos:
            return {"id": sc, "type": "photo", "photos": photos, "caption": caption}
        return None

    # Single video
    if media_type == 2 and med.get("video_versions"):
        vv = med["video_versions"]
        best = max(vv, key=lambda v: int(v.get("width") or 0) * int(v.get("height") or 0))
        if isinstance(best.get("url"), str):
            return {"id": sc, "type": "video", "play": best["url"], "caption": caption}

    # Single photo
    u = _ig_best_image((med.get("image_versions2") or {}).get("candidates"))
    if u:
        return {"id": sc, "type": "photo", "photos": [u], "caption": caption}

    return None


async def handle_instagram_message(event, status_msg, ig_url):
    created_files = []
    try:
        data = await asyncio.to_thread(fetch_instagram_media_info, ig_url)
        if not data:
            await status_msg.edit(
                "❌ **Gagal mengambil media dari link Instagram.**\n"
                "Pastikan postingan publik dan cookie IG (IG_COOKIES_B64) valid kalau IP datacenter."
            )
            return

        media_id = data.get("id", "media")
        caption = data.get("caption") or ""
        base_caption = f"📸 **Instagram** (ID: `{media_id}`)\n🔗 [Link Instagram]({ig_url})"

        # VIDEO
        if data.get("type") == "video" and data.get("play"):
            await status_msg.edit("⬇ **Sedang mendownload video...**")
            video_path = os.path.join(TEMP_DIR, f"{media_id}_{event.id}.mp4")
            created_files.append(video_path)
            ok = await asyncio.to_thread(download_binary, data["play"], video_path, "https://www.instagram.com/")
            if not ok or not os.path.exists(video_path) or os.path.getsize(video_path) == 0:
                await status_msg.edit("❌ **Gagal mendownload file video dari server.**")
                return
            await status_msg.edit("⬆ **Sedang mengunggah video ke Telegram...**")
            duration, width, height = await asyncio.to_thread(get_video_metadata, video_path)
            thumb_path = await asyncio.to_thread(generate_thumbnail, video_path)
            if thumb_path:
                created_files.append(thumb_path)
            attributes = []
            if duration or width or height:
                attributes.append(DocumentAttributeVideo(duration=duration, w=width, h=height, supports_streaming=True))
            await client.send_file(
                event.chat_id, file=video_path,
                caption=(caption + "\n\n" + base_caption) if caption else base_caption,
                thumb=thumb_path, attributes=attributes, reply_to=event.message.id,
            )
            await status_msg.delete()
            return

        # FOTO / CAROUSEL
        photos = data.get("photos") or []
        if not photos:
            await status_msg.edit("❌ **Format media Instagram tidak dikenali.**")
            return
        await status_msg.edit(f"⬇ **Sedang mendownload {len(photos)} foto...**")
        img_paths = []
        for idx, purl in enumerate(photos, start=1):
            img_path = os.path.join(TEMP_DIR, f"{media_id}_{event.id}_{idx}.jpg")
            created_files.append(img_path)
            ok = await asyncio.to_thread(download_binary, purl, img_path, "https://www.instagram.com/")
            if ok and os.path.exists(img_path) and os.path.getsize(img_path) > 0:
                img_paths.append(img_path)
        if not img_paths:
            await status_msg.edit("❌ **Gagal mendownload gambar-gambar postingan.**")
            return
        await status_msg.edit(f"⬆ **Mengunggah {len(img_paths)} foto ke Telegram...**")
        await client.send_file(
            event.chat_id, file=img_paths,
            caption=(caption + "\n\n" + base_caption) if caption else base_caption,
            reply_to=event.message.id,
        )
        await status_msg.delete()
    except Exception as e:
        print(f"Error handling instagram: {e}")
        try:
            await status_msg.edit(f"❌ **Terjadi kesalahan:** {e}")
        except Exception:
            pass
    finally:
        for fpath in created_files:
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass

# HELPER UC DRIVE (uc-share.com / drive.ucweb.com)
# ==========================================
# Alur web UC Drive: share -> save ke akun sendiri -> file/download.
# Tanpa login cuma dapat preview 120 detik lewat video_preview.
UC_URL_PATTERN = r'https?://(?:uc-share\.com|(?:[a-zA-Z0-9_-]+\.)*ucweb\.com)/s/[A-Za-z0-9]+'
UC_API_BASE = "https://m-intldrive.ucweb.com"
UC_DETAIL_API = f"{UC_API_BASE}/1/clouddrive/share/sharepage/v2/detail"
UC_VIDEO_PREVIEW_API = f"{UC_API_BASE}/1/clouddrive/share/sharepage/video_preview"
UC_SAVE_API = f"{UC_API_BASE}/1/clouddrive/share/sharepage/save"
UC_FILE_DOWNLOAD_API = f"{UC_API_BASE}/1/clouddrive/file/download"
UC_PLAY_API = f"{UC_API_BASE}/1/clouddrive/file/v2/play"
# query yang dipakai web UC Drive sendiri (fve= versi frontend, pr=UCBrowser)
UC_PLAY_QUERY = "ve=&fve=1.8.8&pr=UCBrowser&fr=pc&cc=&sys=win32&ut=&ch=&pc="

# Respons API UC Drive bisa terenkripsi (header x-u-content-encoding: wg) yang
# dekripsinya lewat native bridge Electron — mustahil di Python. Header di bawah
# mematikan enkripsi itu (dipakai juga oleh web UC Drive sendiri).
UC_HEADERS = {
    **DEFAULT_HEADERS,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Content-Type": "application/json",
    "Origin": "https://drive.ucweb.com",
    "Referer": "https://drive.ucweb.com/",
    "X-U-Req-Res-Encoding": "no",
}


def extract_uc_share_id(url):
    """Ambil ID share dari link UC Drive. None kalau bukan link share."""
    match = re.search(r'/s/([A-Za-z0-9]+)', url or '')
    return match.group(1) if match else None


def _uc_session():
    """Session requests dengan cookie UC Drive (kalau ada)."""
    session = requests.Session()
    session.headers.update(UC_HEADERS)
    cookie_file = get_uc_cookie_file()
    if cookie_file:
        jar = MozillaCookieJar(cookie_file)
        try:
            jar.load(ignore_discard=True, ignore_expires=True)
            session.cookies.update(jar)
        except Exception as e:
            print(f"cookie uc drive gagal dimuat: {e}")
    return session


def _uc_post_json(session, url, payload, stoken=None):
    """POST JSON ke API UC Drive. Return dict respons atau None."""
    headers = {"x-clouddrive-st": stoken} if stoken else {}
    try:
        res = session.post(url, json=payload, headers=headers, timeout=30)
    except requests.RequestException as e:
        print(f"uc drive request error: {e}")
        return None
    # Error UC Drive tetap dibalas JSON (mis. 404 code=41006 "shared does not exist"),
    # jadi coba parse dulu sebelum menyerah berdasarkan status code.
    try:
        return res.json()
    except ValueError:
        print(f"uc drive status {res.status_code}: {res.text[:160]}")
        return None


def fetch_uc_drive_info(share_id):
    """Ambil metadata share UC Drive (nama file, ukuran, durasi, stoken, fid_token).

    Return dict atau {'error': ...} atau None.
    """
    session = _uc_session()
    payload = {
        "pwd_id": share_id,
        "passcode": "",
        "force": 0,
        "page": 1,
        "size": 50,
        "fetch_banner": "0",
        "fetch_share": "0",
        "fetch_total": 1,
        "sort": "file_type:asc,file_name:asc",
        "banner_platform": "pc",
        "fetch_error_background": 1,
        "web_platform": "pc",
        "fetch_follow_status": 1,
        "ip_limit": 0,
    }
    data = _uc_post_json(session, UC_DETAIL_API, payload)
    if not data:
        return None

    if data.get("code") != 0:
        code = data.get("code")
        message = (data.get("message") or "").lower()
        print(f"uc drive detail gagal: code={code} message={message[:120]}")
        if code == 41006 or "does not exist" in message:
            return {"error": "notfound"}
        if "passcode" in message or code in (41016, 41017):
            return {"error": "private"}
        return {"error": "fail"}

    body = data.get("data") or {}
    token_info = body.get("token_info") or {}
    files = ((body.get("detail_info") or {}).get("list")) or []
    if not files:
        return {"error": "empty"}

    first = files[0]
    return {
        "share_id": share_id,
        "stoken": token_info.get("stoken") or "",
        "title": token_info.get("title") or first.get("file_name") or "",
        "file_name": first.get("file_name") or "",
        "fid": first.get("fid") or "",
        "fid_token": first.get("share_fid_token") or "",
        "size": first.get("size") or 0,
        "duration": first.get("duration") or 0,
        "width": first.get("video_width") or 0,
        "height": first.get("video_height") or 0,
        "format_type": first.get("format_type") or "",
        "thumbnail": first.get("thumbnail") or "",
        "is_video": (first.get("obj_category") == "video"
                     or str(first.get("format_type", "")).startswith("video/")),
        "file_count": len(files),
    }


def fetch_uc_drive_preview(info):
    """Ambil URL preview video (maks 120 detik). Return dict atau None."""
    session = _uc_session()
    params = {
        "fid": info["fid"],
        "fid_token": info["fid_token"],
        "pwd_id": info["share_id"],
        "stoken": info["stoken"],
    }
    headers = {"x-clouddrive-st": info["stoken"]}
    try:
        res = session.get(UC_VIDEO_PREVIEW_API, params=params, headers=headers, timeout=30)
    except requests.RequestException as e:
        print(f"uc drive preview error: {e}")
        return None
    if res.status_code != 200:
        print(f"uc drive preview status {res.status_code}: {res.text[:160]}")
        return None
    try:
        data = res.json()
    except ValueError:
        print(f"uc drive preview balas bukan JSON: {res.text[:160]}")
        return None

    if data.get("code") != 0:
        print(f"uc drive preview gagal: code={data.get('code')} "
              f"message={(data.get('message') or '')[:120]}")
        return None

    body = data.get("data") or {}
    play = body.get("play_info") or {}
    url = play.get("url")
    if not url:
        return None
    return {
        "url": url,
        "duration": play.get("duration") or 0,
        "size": play.get("size") or 0,
        "width": play.get("width") or 0,
        "height": play.get("height") or 0,
        "full_duration": body.get("duration") or 0,
    }


def fetch_uc_drive_full(info):
    """Ambil URL MP4 penuh lewat file/v2/play. Butuh cookie login.

    Respons berisi video_list (satu entri per resolusi), tiap entri punya
    video_info.url (signed OSS URL) dan video_info.size. Pilih yang terbesar.

    Return dict {'url': ..., 'size': ..., 'duration': ...} atau None.
    """
    if not get_uc_cookie_file():
        return None

    session = _uc_session()
    play_payload = {
        "fid": info["fid"],
        "fid_token": info["fid_token"],
        "pwd_id": info["share_id"],
        "stoken": info["stoken"],
    }
    data = _uc_post_json(session, f"{UC_PLAY_API}?{UC_PLAY_QUERY}",
                         play_payload, info["stoken"])
    if not data or data.get("code") != 0:
        code = (data or {}).get("code")
        print(f"uc drive play gagal: code={code} "
              f"message={((data or {}).get('message') or '')[:120]}")
        return None

    video_list = (data.get("data") or {}).get("video_list") or []
    best = None
    for item in video_list:
        vinfo = item.get("video_info") or {}
        if not vinfo.get("url"):
            continue
        if best is None or (vinfo.get("size") or 0) > (best.get("size") or 0):
            best = vinfo
    if not best:
        return None
    return {
        "url": best["url"],
        "size": best.get("size") or info.get("size") or 0,
        "duration": best.get("duration") or info.get("duration") or 0,
    }


def fetch_uc_drive_media(url):
    """Ambil media UC Drive. Coba file asli dulu (kalau ada cookie), lalu preview.

    Return dict:
      {"type": "video", "url": ..., "is_preview": bool, ...}
      {"error": ...}
      None kalau gagal total
    """
    share_id = extract_uc_share_id(url)
    if not share_id:
        return None

    info = fetch_uc_drive_info(share_id)
    if not info:
        return None
    if info.get("error"):
        return info

    if not info.get("is_video"):
        return {"error": "notvideo", "info": info}

    # Jalur 1: file asli (butuh cookie)
    full = fetch_uc_drive_full(info)
    if full:
        print(f"uc drive: file asli ({_fmt_mb(full['size'])})")
        return {
            "type": "video",
            "url": full["url"],
            "is_preview": False,
            "info": info,
            "size": full["size"],
        }

    # Jalur 2: preview 120 detik (tanpa login)
    preview = fetch_uc_drive_preview(info)
    if not preview:
        return {"error": "fail", "info": info}

    print(f"uc drive: preview {preview['duration']}s "
          f"({_fmt_mb(preview['size'])}) dari total {preview['full_duration']}s")
    return {
        "type": "video",
        "url": preview["url"],
        "is_preview": True,
        "info": info,
        "size": preview["size"],
        "preview_duration": preview["duration"],
        "full_duration": preview["full_duration"],
    }

# ==========================================
# HELPER WEB VIDEO (halaman post -> mp4/m3u8)
# ==========================================
# Hanya situs yang memang punya halaman post berisi video sendiri.
# Tiap entri: pola URL + nama tampilan.
WEB_VIDEO_SITES = (
    (r'https?://(?:[a-zA-Z0-9_-]+\.)*sangetods\.net/\S+', "Sangetods"),
)

# Batas aman ukuran file untuk upload via bot token (MB).
MAX_UPLOAD_MB = int(os.getenv("MAX_UPLOAD_MB", "1900"))

# Satu job ekstraksi/unduh per chat supaya nggak rebutan FloodWait.
_web_video_locks = {}


def find_web_video_url(text):
    """Cari URL halaman video (sangetods dkk) di dalam teks. Return (url, label) atau None."""
    for pattern, label in WEB_VIDEO_SITES:
        match = re.search(pattern, text)
        if match:
            return match.group(0).rstrip('.,)'), label
    return None


def _fmt_mb(num_bytes):
    return f"{num_bytes / 1048576:.1f} MB"


async def handle_web_video_message(event, status_msg, page_url, label):
    """Ekstrak URL video dari halaman post, unduh, lalu kirim ke Telegram."""
    chat_key = event.chat_id
    lock = _web_video_locks.setdefault(chat_key, asyncio.Lock())
    if lock.locked():
        await status_msg.edit(
            "⏳ **Masih ada proses yang jalan di chat ini.**\n"
            "Tunggu sampai selesai dulu ya."
        )
        return

    created_files = []
    async with lock:
        try:
            await status_msg.edit(f"🔍 **Mencari video di halaman {label}...**")

            session = await asyncio.to_thread(ve.build_session)
            res = await asyncio.to_thread(ve.extract, session, page_url)

            if not res["videos"]:
                await status_msg.edit(ve.describe_failure(res))
                return

            best = ve.pick_best_video(res["videos"])
            title = res["meta"].get("title")
            if title:
                title = html.unescape(re.sub(r'<[^>]+>', '', title)).strip()

            await status_msg.edit(
                f"✅ **Video ditemukan** ({len(res['videos'])} URL)\n"
                + (f"📝 {title}\n" if title else "")
                + "⬇ **Sedang mendownload...**"
            )

            ext = ".m3u8" if ve.is_hls_url(best) else ".mp4"
            base_name = re.sub(r'[^\w\-]+', '_', (title or "video"))[:60] or "video"
            video_path = os.path.join(TEMP_DIR, f"web_{event.id}_{base_name}{ext}")
            created_files.append(video_path)

            if ve.is_hls_url(best):
                await status_msg.edit("⬇ **Mendownload stream HLS...**")
                ok_path = await asyncio.to_thread(ve.download_hls, best, video_path)
            else:
                ok_path = await asyncio.to_thread(
                    ve.download_media, session, best, video_path, 3
                )

            if not ok_path or not os.path.exists(video_path) or os.path.getsize(video_path) == 0:
                await status_msg.edit(
                    "❌ **Gagal mendownload video dari server.**\n"
                    "URL-nya valid tapi CDN menolak/terputus. Coba lagi nanti."
                )
                return

            size = os.path.getsize(video_path)
            if size > MAX_UPLOAD_MB * 1048576:
                await status_msg.edit(
                    f"⚠️ **File terlalu besar** ({_fmt_mb(size)}).\n"
                    f"Batas upload bot: {MAX_UPLOAD_MB} MB."
                )
                return

            await status_msg.edit(f"⬆ **Mengunggah video ke Telegram** ({_fmt_mb(size)})...")

            duration, width, height = await asyncio.to_thread(get_video_metadata, video_path)
            thumb_path = await asyncio.to_thread(generate_thumbnail, video_path)
            if thumb_path:
                created_files.append(thumb_path)

            attributes = []
            if duration or width or height:
                attributes.append(DocumentAttributeVideo(
                    duration=duration,
                    w=width,
                    h=height,
                    supports_streaming=True
                ))

            caption_lines = [f"🎬 **{label} Video**"]
            if title:
                caption_lines.append(f"📝 {title}")
            if duration:
                caption_lines.append(f"⏱ {duration} detik")
            caption_lines.append(f"🔗 [Link Halaman]({page_url})")

            await client.send_file(
                event.chat_id,
                file=video_path,
                caption="\n".join(caption_lines),
                thumb=thumb_path,
                attributes=attributes,
                reply_to=event.message.id
            )
            await status_msg.delete()

        except FloodWaitError as e:
            await asyncio.sleep(int(e.seconds))
            try:
                await status_msg.edit("⏳ **Kena limit Telegram**, coba kirim ulang link-nya.")
            except Exception:
                pass

        except Exception as e:
            print(f"Error handling web video: {e}")
            try:
                await status_msg.edit(f"❌ **Terjadi kesalahan:** {e}")
            except Exception:
                pass

        finally:
            for fpath in created_files:
                if fpath and os.path.exists(fpath):
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass

# ==========================================
# TELEGRAM BOT HANDLERS
# ==========================================

@client.on(events.NewMessage(pattern=r'^/(start|help)'))
async def start_handler(event):
    welcome_text = (
        "👋 **Selamat datang di TikTok, Facebook, X, UC Drive & Web Video Downloader Bot!**\n\n"
        "Kirimkan link TikTok, Facebook/Reels, X/Twitter, UC Drive, atau halaman post video "
        "(sangetods) ke sini, dan saya akan mengunduh serta mengirimkannya.\n\n"
        "📌 **Format yang didukung:**\n"
        "• `https://vt.tiktok.com/...`\n"
        "• `https://www.tiktok.com/@user/video/...`\n"
        "• `https://www.tiktok.com/@user/photo/...`\n"
        "• `https://www.facebook.com/reel/...`\n"
        "• `https://www.facebook.com/share/r/...`\n"
        "• `https://www.facebook.com/share/...`\n"
        "• `https://www.facebook.com/.../posts/...`\n"
        "• `https://fb.watch/...`\n"
        "• `https://x.com/user/status/...`\n"
        "• `https://twitter.com/user/status/...`\n"
        "• `https://uc-share.com/s/...`\n"
        "• `https://drive.ucweb.com/s/...`\n"
        "• `https://sangetods.net/judul-post/`\n\n"
        "_Silakan tempel (paste) link-nya sekarang!_"
    )
    await event.reply(welcome_text)


async def send_facebook_photos(event, status_msg, fb_url, created_files, photos=None):
    """Ambil + kirim foto postingan Facebook (single/carousel). True kalau terkirim."""
    await status_msg.edit("🖼 **Sedang memproses foto postingan...**")
    if not photos:
        photos = await asyncio.to_thread(fetch_facebook_photos, fb_url)
    if not photos:
        return False

    await status_msg.edit(f"⬇ **Sedang mendownload {len(photos)} foto...**")
    img_paths = []
    for idx, photo_url in enumerate(photos, start=1):
        img_path = os.path.join(TEMP_DIR, f"fb_photo_{event.id}_{idx}.jpg")
        created_files.append(img_path)
        ok = await asyncio.to_thread(download_binary, photo_url, img_path, "https://www.facebook.com/")
        if ok and os.path.exists(img_path) and os.path.getsize(img_path) > 0:
            img_paths.append(img_path)

    if not img_paths:
        return False

    await status_msg.edit(f"⬆ **Mengunggah {len(img_paths)} foto ke Telegram...**")
    caption = (
        f"🖼 **Facebook Photo** ({len(img_paths)} foto)\n"
        f"🔗 [Link Facebook]({fb_url})"
    )
    await client.send_file(
        event.chat_id,
        file=img_paths,
        caption=caption,
        reply_to=event.message.id
    )
    await status_msg.delete()
    return True


async def handle_facebook_message(event, status_msg, fb_url):
    """Download media Facebook/Reels: scrape langsung dulu, lalu getmyfb & yt-dlp."""
    created_files = []
    quality = "HD"
    try:
        media_id = extract_facebook_media_id(fb_url)
        video_path = None
        photos_tried = False

        # Jalur 1: scrape halaman Facebook langsung (paling andal, tanpa pihak ketiga)
        direct = await asyncio.to_thread(fetch_facebook_media_direct, fb_url)
        if direct and direct.get("type") == "video" and direct.get("play"):
            quality = direct.get("quality", "HD")
            await status_msg.edit(f"⬇ **Sedang mendownload video ({quality})...**")
            video_path = os.path.join(TEMP_DIR, f"fb_{media_id}_{event.id}.mp4")
            created_files.append(video_path)
            ok = await asyncio.to_thread(
                download_binary, direct["play"], video_path, "https://www.facebook.com/"
            )
            if not ok or not os.path.exists(video_path) or os.path.getsize(video_path) == 0:
                print("Download langsung dari facebook gagal, lanjut jalur cadangan")
                video_path = None

        # Post foto hasil scrape langsung
        if not video_path and direct and direct.get("type") == "photo":
            photos_tried = True
            if await send_facebook_photos(event, status_msg, fb_url, created_files,
                                          direct.get("photos")):
                return

        # Jalur 2: getmyfb.com (sering kena captcha/rate limit, tapi tetap dicoba)
        if not video_path:
            data = await asyncio.to_thread(fetch_facebook_media_info, fb_url)

            if data and data.get("error") == "private":
                await status_msg.edit(
                    "🔒 **Video ini privat / tidak bisa diakses publik.**\n"
                    "Coba link dari postingan yang publik ya."
                )
                return

            # Post foto: getmyfb nandain "Download Photo" -> kita scrape sendiri halamannya
            if data and data.get("kind") == "photo":
                photos_tried = True
                if await send_facebook_photos(event, status_msg, fb_url, created_files):
                    return

            if data and data.get("play"):
                quality = data.get("quality", "HD")
                await status_msg.edit(f"⬇ **Sedang mendownload video ({quality})...**")
                video_path = os.path.join(TEMP_DIR, f"fb_{media_id}_{event.id}.mp4")
                created_files.append(video_path)
                ok = await asyncio.to_thread(download_binary, data["play"], video_path, "https://getmyfb.com/")
                if not ok or not os.path.exists(video_path) or os.path.getsize(video_path) == 0:
                    print("Download dari link getmyfb gagal, pindah ke yt-dlp")
                    video_path = None

        # Jalur 3: yt-dlp, download langsung dari facebook.com
        if not video_path:
            await status_msg.edit("🔁 **Sumber pertama nggak bisa dipakai, coba jalur cadangan...**")
            result = await asyncio.to_thread(
                download_facebook_via_ytdlp, fb_url, TEMP_DIR, f"fb_{media_id}_{event.id}"
            )
            if result:
                video_path, height = result
                created_files.append(video_path)
                quality = f"{height}p" if height else "HD"

        # Post foto yang nggak ketebak jalur lain (misal link /share/p/...)
        if not video_path and not photos_tried:
            if await send_facebook_photos(event, status_msg, fb_url, created_files):
                return

        if not video_path:
            await status_msg.edit(
                "❌ **Gagal mengambil media dari link Facebook tersebut.**\n"
                "Pastikan postingan publik dan link masih aktif. Kalau postingan cuma "
                "dibagikan ke grup/teman tertentu, Facebook nggak ngebolehin diunduh."
            )
            return

        await status_msg.edit("⬆ **Sedang mengunggah video ke Telegram...**")

        duration, width, height = await asyncio.to_thread(get_video_metadata, video_path)
        if width and height:
            # video vertikal (reels) -> kualitas pakai sisi pendek, misal 720p
            quality = f"{min(width, height)}p"
        thumb_path = await asyncio.to_thread(generate_thumbnail, video_path)
        if thumb_path:
            created_files.append(thumb_path)

        attributes = []
        if duration or width or height:
            attributes.append(DocumentAttributeVideo(
                duration=duration,
                w=width,
                h=height,
                supports_streaming=True
            ))

        caption = (
            f"🎬 **Facebook Video** ({quality})\n"
            f"🔗 [Link Facebook]({fb_url})"
        )

        await client.send_file(
            event.chat_id,
            file=video_path,
            caption=caption,
            thumb=thumb_path,
            attributes=attributes,
            reply_to=event.message.id
        )
        await status_msg.delete()

    except Exception as e:
        print(f"Error handling Facebook message: {e}")
        try:
            await status_msg.edit(f"❌ **Terjadi kesalahan:** {e}")
        except Exception:
            pass

    finally:
        for fpath in created_files:
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass


async def handle_twitter_message(event, status_msg, tweet_url, tweet_id):
    """Download media tweet (video/GIF/foto) lalu kirim ke Telegram."""
    created_files = []
    try:
        data = await asyncio.to_thread(fetch_twitter_media_info, tweet_id)

        if data and data.get("error") == "notfound":
            await status_msg.edit(
                "❌ **Tweet-nya nggak ketemu.**\n"
                "Bisa jadi sudah dihapus, akun dikunci, atau tweet-nya privat."
            )
            return

        if not data:
            await status_msg.edit(
                "❌ **Gagal mengambil media dari link X/Twitter tersebut.**\n"
                "Coba lagi beberapa saat atau pakai link tweet lain."
            )
            return

        items = data.get("items") or []
        caption_head = f"@{data['author']}" if data.get("author") else "X"

        if not items:
            teks = (data.get("text") or "").strip()
            await status_msg.edit(
                f"ℹ️ **Tweet ini nggak ada video/fotonya.**\n\n"
                f"{teks[:600] if teks else '(tanpa teks)'}"
            )
            return

        videos = [i for i in items if i.get("kind") == "video"]
        photos = [i for i in items if i.get("kind") == "photo"]
        total = len(items)
        sent_any = False
        video_idx = 0
        photo_paths = []
        photo_count = len(photos[:10])

        for idx, item in enumerate(items, start=1):
            kind = item.get("kind")

            if kind == "video":
                video_idx += 1
                await status_msg.edit(
                    f"⬇ **Mendownload video {video_idx}/{len(videos)}...**"
                )
                video_path = os.path.join(TEMP_DIR, f"x_{tweet_id}_{event.id}_{idx}.mp4")
                created_files.append(video_path)

                ok = await asyncio.to_thread(
                    download_binary, item["url"], video_path, "https://x.com/"
                )
                if not ok or not os.path.exists(video_path) or os.path.getsize(video_path) == 0:
                    await status_msg.edit("❌ **Gagal mendownload file video dari server X.**")
                    return

                await status_msg.edit("⬆ **Sedang mengunggah video ke Telegram...**")

                duration, width, height = await asyncio.to_thread(get_video_metadata, video_path)
                if not duration and item.get("duration"):
                    duration = int(item["duration"])
                if not width and item.get("width"):
                    width = int(item["width"])
                if not height and item.get("height"):
                    height = int(item["height"])

                thumb_path = await asyncio.to_thread(generate_thumbnail, video_path)
                if thumb_path:
                    created_files.append(thumb_path)

                attributes = []
                if duration or width or height:
                    attributes.append(DocumentAttributeVideo(
                        duration=duration,
                        w=width,
                        h=height,
                        supports_streaming=True
                    ))

                label = "GIF" if item.get("is_gif") else "Video"
                caption = f"🎬 **{label} dari {caption_head}**\n🔗 [Link tweet]({tweet_url})"
                if total > 1:
                    caption += f"\n({idx}/{total})"

                await client.send_file(
                    event.chat_id,
                    file=video_path,
                    caption=caption,
                    thumb=thumb_path,
                    attributes=attributes,
                    reply_to=event.message.id
                )
                sent_any = True

            elif kind == "photo":
                if len(photo_paths) >= 10:
                    continue
                pidx = len(photo_paths) + 1
                await status_msg.edit(f"⬇ **Mendownload foto {pidx}/{photo_count}...**")
                img_path = os.path.join(TEMP_DIR, f"x_{tweet_id}_{event.id}_{idx}.jpg")
                created_files.append(img_path)
                ok = await asyncio.to_thread(download_binary, item["url"], img_path, "https://x.com/")
                if ok and os.path.exists(img_path) and os.path.getsize(img_path) > 0:
                    photo_paths.append(img_path)
                else:
                    print(f"gagal download foto X: {item.get('url')}")

        if photo_paths:
            await status_msg.edit(f"⬆ **Mengunggah {len(photo_paths)} foto ke Telegram...**")
            await client.send_file(
                event.chat_id,
                file=photo_paths,
                caption=f"🖼 **Foto dari {caption_head}**\n🔗 [Link tweet]({tweet_url})",
                reply_to=event.message.id
            )
            sent_any = True

        if not sent_any:
            await status_msg.edit("❌ **Gagal mendownload media dari server X.**")
            return

        await status_msg.delete()

    except Exception as e:
        print(f"Error handling X/Twitter message: {e}")
        try:
            await status_msg.edit(f"❌ **Terjadi kesalahan:** {e}")
        except Exception:
            pass

    finally:
        for fpath in created_files:
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass


async def handle_uc_drive_message(event, status_msg, uc_url):
    """Download video UC Drive (file asli kalau ada cookie, kalau tidak preview)."""
    created_files = []
    try:
        await status_msg.edit("🔍 **Mengambil info file dari UC Drive...**")
        data = await asyncio.to_thread(fetch_uc_drive_media, uc_url)

        if not data:
            await status_msg.edit(
                "❌ **Gagal mengambil media dari link UC Drive tersebut.**\n"
                "Pastikan link share masih aktif dan bisa diakses publik."
            )
            return

        if data.get("error") == "private":
            await status_msg.edit(
                "🔒 **Link UC Drive ini privat / butuh passcode.**\n"
                "Minta link share publik dari pengirimnya ya."
            )
            return

        if data.get("error") == "notfound":
            await status_msg.edit(
                "❌ **Link UC Drive-nya nggak ketemu.**\n"
                "Share-nya mungkin sudah dihapus atau link-nya salah."
            )
            return

        if data.get("error") == "notvideo":
            info = data.get("info") or {}
            await status_msg.edit(
                f"ℹ️ **File ini bukan video** ({info.get('file_name') or '?'}).\n"
                "Bot cuma bisa mengunduh video dari UC Drive."
            )
            return

        if data.get("error"):
            await status_msg.edit(
                "❌ **Gagal mengambil video dari UC Drive.**\n"
                "Server UC Drive menolak permintaan. Coba lagi nanti."
            )
            return

        info = data.get("info") or {}
        is_preview = data.get("is_preview")
        file_name = info.get("file_name") or "video.mp4"

        if is_preview:
            await status_msg.edit(
                f"⚠️ **Cuma dapat preview {data.get('preview_duration')} detik** "
                f"dari total {data.get('full_duration')} detik.\n"
                "File asli butuh login UC Drive (cookie).\n"
                "⬇ **Mendownload preview...**"
            )
        else:
            await status_msg.edit(
                f"✅ **File asli ditemukan** ({_fmt_mb(data.get('size') or 0)})\n"
                "⬇ **Sedang mendownload...**"
            )

        safe_name = re.sub(r'[^\w\-]+', '_', os.path.splitext(file_name)[0])[:60] or "video"
        video_path = os.path.join(TEMP_DIR, f"uc_{event.id}_{safe_name}.mp4")
        created_files.append(video_path)

        ok = await asyncio.to_thread(
            download_binary, data["url"], video_path, "https://drive.ucweb.com/"
        )
        if not ok or not os.path.exists(video_path) or os.path.getsize(video_path) == 0:
            await status_msg.edit(
                "❌ **Gagal mendownload file dari server UC Drive.**\n"
                "URL-nya valid tapi CDN menolak/terputus. Coba lagi nanti."
            )
            return

        size = os.path.getsize(video_path)
        if size > MAX_UPLOAD_MB * 1048576:
            await status_msg.edit(
                f"⚠️ **File terlalu besar** ({_fmt_mb(size)}).\n"
                f"Batas upload bot: {MAX_UPLOAD_MB} MB."
            )
            return

        await status_msg.edit(f"⬆ **Mengunggah video ke Telegram** ({_fmt_mb(size)})...")

        duration, width, height = await asyncio.to_thread(get_video_metadata, video_path)
        thumb_path = await asyncio.to_thread(generate_thumbnail, video_path)
        if thumb_path:
            created_files.append(thumb_path)

        attributes = []
        if duration or width or height:
            attributes.append(DocumentAttributeVideo(
                duration=duration,
                w=width,
                h=height,
                supports_streaming=True
            ))

        caption_lines = [f"🎬 **UC Drive Video** — {file_name}"]
        if is_preview:
            caption_lines.append(
                f"⚠️ **Preview {data.get('preview_duration')}s** "
                f"dari total {data.get('full_duration')}s (bukan file penuh)"
            )
        if duration:
            caption_lines.append(f"⏱ {duration} detik")
        caption_lines.append(f"🔗 [Link UC Drive]({uc_url})")

        await client.send_file(
            event.chat_id,
            file=video_path,
            caption="\n".join(caption_lines),
            thumb=thumb_path,
            attributes=attributes,
            reply_to=event.message.id
        )
        await status_msg.delete()

    except FloodWaitError as e:
        await asyncio.sleep(int(e.seconds))
        try:
            await status_msg.edit("⏳ **Kena limit Telegram**, coba kirim ulang link-nya.")
        except Exception:
            pass

    except Exception as e:
        print(f"Error handling UC Drive message: {e}")
        try:
            await status_msg.edit(f"❌ **Terjadi kesalahan:** {e}")
        except Exception:
            pass

    finally:
        for fpath in created_files:
            if fpath and os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass


@client.on(events.NewMessage)
async def message_handler(event):
    text = event.raw_text.strip()
    if text.startswith("/"):
        return

    # Link UC Drive (uc-share.com / drive.ucweb.com)
    uc_match = re.search(UC_URL_PATTERN, text)
    if uc_match:
        uc_url = uc_match.group(0).rstrip('.,)')
        status_msg = await event.reply("⏳ **Sedang memproses link UC Drive...**")
        await handle_uc_drive_message(event, status_msg, uc_url)
        return

    # Halaman web berisi video (sangetods dkk)
    web_hit = find_web_video_url(text)
    if web_hit:
        page_url, label = web_hit
        status_msg = await event.reply(f"⏳ **Sedang memproses link {label}...**")
        await handle_web_video_message(event, status_msg, page_url, label)
        return

    # Link X / Twitter
    tw_match = re.search(TWITTER_URL_PATTERN, text)
    if tw_match:
        tweet_url = tw_match.group(0).rstrip('.,)')
        tweet_id = extract_tweet_id(tweet_url)
        if tweet_id:
            status_msg = await event.reply("⏳ **Sedang memproses link X/Twitter...**")
            await handle_twitter_message(event, status_msg, tweet_url, tweet_id)
            return

    # Link Facebook / Reels
    fb_match = re.search(FACEBOOK_URL_PATTERN, text)
    if fb_match:
        fb_url = fb_match.group(0).rstrip('.,)')
        if is_facebook_media_url(fb_url):
            status_msg = await event.reply("⏳ **Sedang memproses link Facebook...**")
            await handle_facebook_message(event, status_msg, fb_url)
            return

    # Link Instagram (p/reel/tv)
    ig_match = re.search(IG_URL_PATTERN, text)
    if ig_match:
        ig_url = ig_match.group(0).rstrip('.,)')
        status_msg = await event.reply("⏳ **Sedang memproses link Instagram...**")
        await handle_instagram_message(event, status_msg, ig_url)
        return

    # Cari URL TikTok di dalam pesan
    pattern = r'https?://(?:(?:[a-zA-Z0-9_-]+\.)?tiktok\.com)/\S+'
    match = re.search(pattern, text)
    if not match:
        return

    tiktok_url = match.group(0)
    status_msg = await event.reply("⏳ **Sedang memproses link TikTok...**")

    created_files = []

    try:
        data = await asyncio.to_thread(fetch_tiktok_media_info, tiktok_url)
        if not data:
            await status_msg.edit(
                "❌ **Gagal mengambil media dari link TikTok tersebut.**\n"
                "Pastikan postingan bersifat publik dan link masih aktif."
            )
            return

        media_id = data.get("id", "media")
        media_type = data.get("type")

        # ----------------------------------------------------
        # KASUS 1: VIDEO TIKTOK
        # ----------------------------------------------------
        if media_type == "video" and data.get("play"):
            await status_msg.edit("⬇ **Sedang mendownload video...**")
            video_path = os.path.join(TEMP_DIR, f"{media_id}_{event.id}.mp4")
            created_files.append(video_path)

            ok = await asyncio.to_thread(download_binary, data["play"], video_path)
            if not ok or not os.path.exists(video_path) or os.path.getsize(video_path) == 0:
                await status_msg.edit("❌ **Gagal mendownload file video dari server.**")
                return

            await status_msg.edit("⬆ **Sedang mengunggah video ke Telegram...**")

            duration, width, height = await asyncio.to_thread(get_video_metadata, video_path)
            thumb_path = await asyncio.to_thread(generate_thumbnail, video_path)
            if thumb_path:
                created_files.append(thumb_path)

            attributes = []
            if duration or width or height:
                attributes.append(DocumentAttributeVideo(
                    duration=duration,
                    w=width,
                    h=height,
                    supports_streaming=True
                ))

            caption = (
                f"🎬 **TikTok Video** (ID: `{media_id}`)\n"
                f"🔗 [Link TikTok]({tiktok_url})"
            )

            await client.send_file(
                event.chat_id,
                file=video_path,
                caption=caption,
                thumb=thumb_path,
                attributes=attributes,
                reply_to=event.message.id
            )
            await status_msg.delete()

        # ----------------------------------------------------
        # KASUS 2: POSTINGAN FOTO / CAROUSEL
        # ----------------------------------------------------
        elif media_type == "photo" and data.get("images"):
            images = data["images"]
            total_img = len(images)
            await status_msg.edit(f"⬇ **Sedang mendownload {total_img} foto...**")

            img_paths = []
            for idx, img_url in enumerate(images, start=1):
                img_path = os.path.join(TEMP_DIR, f"{media_id}_{event.id}_{idx}.jpg")
                created_files.append(img_path)
                ok = await asyncio.to_thread(download_binary, img_url, img_path)
                if ok and os.path.exists(img_path) and os.path.getsize(img_path) > 0:
                    img_paths.append(img_path)

            if not img_paths:
                await status_msg.edit("❌ **Gagal mendownload gambar-gambar postingan.**")
                return

            await status_msg.edit(f"⬆ **Mengunggah {len(img_paths)} foto ke Telegram...**")

            caption = (
                f"📸 **TikTok Photo Album** ({len(img_paths)} Foto)\n"
                f"🔗 [Link TikTok]({tiktok_url})"
            )

            await client.send_file(
                event.chat_id,
                file=img_paths,
                caption=caption,
                reply_to=event.message.id
            )
            await status_msg.delete()

        else:
            await status_msg.edit("❌ **Format media TikTok tidak dikenali.**")

    except Exception as e:
        print(f"Error handling message: {e}")
        try:
            await status_msg.edit(f"❌ **Terjadi kesalahan:** {e}")
        except Exception:
            pass

    finally:
        for fpath in created_files:
            if os.path.exists(fpath):
                try:
                    os.remove(fpath)
                except Exception:
                    pass


# ==========================================
# MAIN ENTRYPOINT
# ==========================================
async def start_bot():
    # Jalankan HTTP Health Check Server untuk Koyeb / Cloud
    await start_healthcheck_server()

    # Jalankan Telegram Bot Client
    await client.start(bot_token=BOT_TOKEN)

    me = await client.get_me()
    print("=" * 45)
    print("🤖 TIKTOK, FACEBOOK & X DOWNLOADER TELEGRAM BOT")
    print(f"✅ Bot Berhasil Berjalan!")
    print(f"   Nama    : {me.first_name}")
    print(f"   Username: @{me.username}")
    print(f"   Bot ID  : {me.id}")
    cookie_file = get_facebook_cookie_file()
    print(f"   Cookie FB: {'ada (' + os.path.basename(cookie_file) + ')' if cookie_file else 'nggak ada'}")
    print("=" * 45)
    print("Menunggu pesan link TikTok / Facebook / X... (Ctrl+C untuk stop)")

    await client.run_until_disconnected()


def main():
    print("Menghubungkan ke Telegram...")
    client.loop.run_until_complete(start_bot())


if __name__ == '__main__':
    main()
