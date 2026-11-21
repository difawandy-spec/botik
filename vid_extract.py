#!/usr/bin/env python3
"""
vid_extract.py — Ekstraktor URL video (mp4 / m3u8) dari sebuah halaman web.

Diadaptasi dari sangtod/main.py (tanpa CLI / menu / progress bar stdout),
supaya bisa dipakai langsung oleh bot Telegram.

Strategi berlapis (fallback otomatis):
  1. WordPress REST API   -> meta.video_url / embed / trailer
  2. Scan HTML + JS       -> regex mp4/m3u8, og:video, JSON-LD, <source>, data-*
  3. Mode browser         -> Playwright menangkap request media (opsional)

Semua fungsi sinkron (blocking) — panggil lewat asyncio.to_thread() dari bot.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from html import unescape as html_unescape
from urllib.parse import unquote, urljoin, urlparse

import requests

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

MEDIA_EXTS = ("mp4", "m3u8", "webm", "mkv", "m4v", "mov")

ABS_MEDIA_RE = re.compile(
    r"""https?://[^\s"'<>\\]+?\.(?:""" + "|".join(MEDIA_EXTS) + r""")(?:\?[^\s"'<>\\]*)?""",
    re.IGNORECASE,
)

REL_MEDIA_RE = re.compile(
    r"""["']([^"'<>\s]+?\.(?:""" + "|".join(MEDIA_EXTS) + r""")(?:\?[^"'<>\s]*)?)["']""",
    re.IGNORECASE,
)

VIDEO_META_KEYS = (
    "video_url", "videoUrl", "video", "embed", "embed_url",
    "trailer_url", "trailerUrl", "stream", "stream_url",
    "file", "src", "url", "source", "hls", "m3u8",
)

SKIP_KEYS = {"tracking_url", "thumb", "thumbnail", "poster", "image", "preview"}


# --------------------------------------------------------------------------- #
# Utilitas
# --------------------------------------------------------------------------- #
def build_session(referer: str | None = None) -> requests.Session:
    s = requests.Session()
    s.headers.update(
        {
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,id;q=0.8",
            "Connection": "keep-alive",
        }
    )
    if referer:
        s.headers["Referer"] = referer
    return s


def unescape_text(text: str) -> str:
    """Normalisasi escape umum di HTML/JS (\\/ , \\u002F , &amp;)."""
    text = text.replace("\\/", "/")
    text = re.sub(r"\\u002[fF]", "/", text)
    text = re.sub(r"\\u0026", "&", text)
    text = text.replace("&amp;", "&").replace("&#038;", "&")
    return text


def is_media_url(url: str) -> bool:
    path = urlparse(url).path.lower()
    return any(path.endswith("." + ext) for ext in MEDIA_EXTS)


def absolutize(url: str, base_url: str) -> str:
    """Jadikan URL media absolut terhadap halaman sumber.

    WordPress sering menyimpan path relatif (`/videos/x.mp4`) atau
    protocol-relative (`//cdn/x.mp4`) di `meta` — keduanya harus
    dinormalisasi sebelum diverifikasi/diunduh.
    """
    if not url:
        return url
    url = unescape_text(url.strip())
    if url.startswith("//"):
        return urlparse(base_url).scheme + ":" + url
    if url.startswith("/") or not urlparse(url).scheme:
        return urljoin(base_url, url)
    return url


def is_hls_url(url: str) -> bool:
    return urlparse(url).path.lower().endswith(".m3u8")


def dedupe(urls):
    """Buang duplikat; anggap sama bila path identik setelah di-decode."""
    seen, out = set(), []
    for u in urls:
        if not u:
            continue
        p = urlparse(u)
        key = unquote(p.path) + "?" + p.query
        if key in seen:
            continue
        seen.add(key)
        out.append(u)
    return out


def site_root(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


def slug_from_url(url: str) -> str | None:
    path = urlparse(url).path.strip("/")
    if not path:
        return None
    return path.split("/")[-1]


def verify_url(session: requests.Session, url: str, timeout: int = 15) -> tuple[bool, str]:
    """Cek apakah URL benar-benar menyajikan media. Return (ok, keterangan)."""
    try:
        resp = session.get(url, headers={"Range": "bytes=0-1023"}, stream=True, timeout=timeout)
        ctype = resp.headers.get("Content-Type", "").split(";")[0]
        status = resp.status_code
        resp.close()
        if status in (200, 206) and ctype.startswith(
            (
                "video/",
                "audio/",
                "application/octet-stream",
                "application/vnd.apple.mpegurl",
                "application/x-mpegurl",
            )
        ):
            return True, f"{status} {ctype}"
        return False, f"{status} {ctype or 'unknown'}"
    except requests.RequestException as exc:
        return False, f"error: {exc}"


# --------------------------------------------------------------------------- #
# Strategi 1: scan HTML / JS
# --------------------------------------------------------------------------- #
def extract_from_html(html: str, base_url: str) -> list[str]:
    if not html:
        return []

    text = unescape_text(html)
    found: list[str] = []

    for m in ABS_MEDIA_RE.finditer(text):
        found.append(m.group(0))

    for m in REL_MEDIA_RE.finditer(text):
        candidate = m.group(1)
        if candidate.startswith("//"):
            found.append(urlparse(base_url).scheme + ":" + candidate)
        elif candidate.startswith("/") or not urlparse(candidate).scheme:
            found.append(urljoin(base_url, candidate))
        else:
            found.append(candidate)

    found = [u for u in found if is_media_url(u)]
    return dedupe(found)


# --------------------------------------------------------------------------- #
# Strategi 2: WordPress REST API
# --------------------------------------------------------------------------- #
def _walk_json(obj, out: list[str]) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in SKIP_KEYS:
                continue
            if isinstance(v, str) and k in VIDEO_META_KEYS and is_media_url(v):
                out.append(v)
            _walk_json(v, out)
    elif isinstance(obj, list):
        for item in obj:
            _walk_json(item, out)


def extract_from_wordpress(session: requests.Session, page_url: str) -> dict:
    info: dict = {"ok": False, "videos": [], "meta": {}, "http_status": None}
    root = site_root(page_url)
    parsed = urlparse(page_url)
    slug = slug_from_url(page_url)

    params = {"slug": slug, "_fields": "id,slug,link,title,date,meta,content,excerpt"}

    qs_id = None
    for part in parsed.query.split("&"):
        if part.startswith("p=") and part[2:].isdigit():
            qs_id = part[2:]

    endpoints = []
    if qs_id:
        endpoints.append(f"{root}/wp-json/wp/v2/posts/{qs_id}")
    endpoints.append(f"{root}/wp-json/wp/v2/posts")

    for api in endpoints:
        try:
            resp = session.get(
                api, params=None if qs_id else params, timeout=20, allow_redirects=True
            )
            info["http_status"] = resp.status_code
            if resp.status_code >= 500:
                # origin mati (522/524 dst) -> endpoint lain juga bakal gagal
                return info
            if resp.status_code != 200 or "json" not in resp.headers.get("Content-Type", ""):
                continue
            data = resp.json()
            post = data[0] if isinstance(data, list) else data
            if not isinstance(post, dict) or "id" not in post:
                continue

            meta = post.get("meta") or {}
            info["meta"] = {
                "id": post.get("id"),
                "slug": post.get("slug"),
                "title": html_unescape(re.sub(r"<[^>]+>", "", (post.get("title") or {}).get("rendered") or "")).strip() or None,
                "date": post.get("date"),
                "duration": meta.get("duration"),
                "thumb": meta.get("thumb"),
                "embed": meta.get("embed"),
                "trailer_url": meta.get("trailer_url"),
                "source": "wp-rest-api",
            }

            videos: list[str] = []
            for key in ("video_url", "embed", "trailer_url"):
                val = meta.get(key)
                if isinstance(val, str) and is_media_url(absolutize(val, page_url)):
                    videos.append(absolutize(val, page_url))

            _walk_json(meta, videos)
            videos = [absolutize(v, page_url) for v in videos]
            content_html = (post.get("content") or {}).get("rendered", "")
            videos.extend(extract_from_html(content_html, page_url))

            info["videos"] = dedupe(videos)
            info["ok"] = True
            return info
        except (requests.RequestException, ValueError):
            continue

    return info


# --------------------------------------------------------------------------- #
# Strategi 3: browser (opsional, Playwright)
# --------------------------------------------------------------------------- #
def extract_with_browser(page_url: str, timeout: int = 45) -> list[str]:
    """Buka halaman dengan Chromium headless dan tangkap request media."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return []

    captured: list[str] = []

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(
            user_agent=USER_AGENT,
            viewport={"width": 1366, "height": 768},
            locale="en-US",
        )
        page = context.new_page()

        def on_request(req):
            url = req.url
            if is_media_url(url) or req.resource_type == "media":
                captured.append(url)

        page.on("request", on_request)
        try:
            page.goto(page_url, wait_until="domcontentloaded", timeout=timeout * 1000)
            page.wait_for_timeout(6000)
            captured.extend(extract_from_html(page.content(), page_url))
        except Exception:  # noqa: BLE001
            pass
        finally:
            context.close()
            browser.close()

    return dedupe([u for u in captured if is_media_url(u)])


# --------------------------------------------------------------------------- #
# Orkestrasi
# --------------------------------------------------------------------------- #
def _verify_many(session: requests.Session, urls: list[str], workers: int = 4):
    """Verifikasi banyak URL secara paralel. Return (good, bad)."""
    good, bad = [], []

    def _check(u):
        return u, verify_url(session, u)

    with ThreadPoolExecutor(max_workers=workers) as pool:
        for u, (ok, note) in pool.map(_check, urls):
            if ok:
                good.append(u)
            else:
                bad.append({"url": u, "reason": note})
    return good, bad


def extract(
    session: requests.Session,
    page_url: str,
    use_browser: bool = False,
    verify: bool = True,
) -> dict:
    """Ekstrak URL video dari satu halaman. Selalu return dict (tidak raise)."""
    result = {
        "page": page_url,
        "ok": False,
        "sources": [],
        "meta": {},
        "videos": [],
        "invalid": [],
    }

    videos: list[str] = []

    # --- Strategi 1: WordPress API ---
    wp = extract_from_wordpress(session, page_url)
    if wp["ok"]:
        result["meta"].update(wp["meta"])
        videos.extend(wp["videos"])
        result["sources"].append("wp-rest-api")

    # Origin jelas mati (5xx) -> strategi lain tidak ada gunanya, hemat waktu.
    if (wp.get("http_status") or 0) >= 500:
        result["meta"]["http_status"] = wp["http_status"]
        result["meta"]["final_url"] = page_url
        return result

    # --- Strategi 2: HTML langsung ---
    html_videos: list[str] = []
    try:
        resp = session.get(page_url, timeout=25, allow_redirects=True)
        result["meta"]["http_status"] = resp.status_code
        result["meta"]["final_url"] = resp.url
        if resp.status_code == 200:
            html_videos = extract_from_html(resp.text, resp.url)
            if html_videos:
                result["sources"].append("html-scan")
    except requests.RequestException as exc:
        result["meta"]["http_error"] = str(exc)

    videos.extend(html_videos)

    # --- Strategi 3: browser ---
    # Jangan buang waktu buka browser kalau server target jelas-jelas mati
    # (5xx / koneksi gagal) — hasilnya pasti kosong.
    status = result["meta"].get("http_status")
    server_dead = bool(result["meta"].get("http_error")) or (status is not None and status >= 500)
    if not server_dead and (use_browser or not videos):
        browser_videos = extract_with_browser(page_url)
        if browser_videos:
            videos.extend(browser_videos)
            result["sources"].append("browser")

    result["videos"] = dedupe(videos)

    # --- Verifikasi: buang URL yang tidak menyajikan media ---
    if verify and result["videos"]:
        good, bad = _verify_many(session, result["videos"])
        result["videos"] = good
        result["invalid"] = bad
        result["sources"].append("verified")

    result["ok"] = bool(result["videos"])
    return result


def pick_best_video(urls: list[str]) -> str | None:
    """Pilih kandidat paling mungkin diputar langsung (mp4 > webm/mkv > m3u8)."""
    if not urls:
        return None

    def score(u: str) -> tuple:
        path = urlparse(u).path.lower()
        if path.endswith(".mp4"):
            tier = 3
        elif path.endswith((".webm", ".mkv", ".m4v", ".mov")):
            tier = 2
        elif path.endswith(".m3u8"):
            tier = 1
        else:
            tier = 0
        return (tier, len(path))

    return max(urls, key=score)


def describe_failure(res: dict) -> str:
    """Pesan ramah untuk pengguna saat ekstraksi gagal."""
    meta = res.get("meta") or {}
    status = meta.get("http_status")
    page = res.get("page", "")
    final = meta.get("final_url") or ""
    host_page = urlparse(page).netloc
    host_final = urlparse(final).netloc if final else ""

    if status in (520, 521, 522, 523, 524):
        return (
            f"❌ **Server target tidak merespons** (HTTP {status}).\n"
            "Cloudflare tidak bisa menghubungi server aslinya — ini masalah di sisi "
            "situs target, bukan di bot. Coba lagi nanti."
        )
    if status == 404:
        return "❌ **Halaman tidak ditemukan** (HTTP 404). Cek lagi link-nya."
    if status in (403, 401):
        return f"❌ **Akses ditolak** (HTTP {status}). Situs mungkin memblokir bot."
    if status and host_final and host_final != host_page:
        return (
            f"❌ **Tidak ada video yang bisa diambil.**\n"
            f"Halaman dialihkan ke `{host_final}` (cloaking), jadi konten aslinya tidak terlihat."
        )
    if meta.get("http_error"):
        return f"❌ **Gagal membuka halaman:** `{meta['http_error'][:120]}`"
    if status and status != 200:
        return f"❌ **Halaman membalas HTTP {status}**, tidak ada video yang bisa diambil."
    return (
        "❌ **Tidak ada URL video yang ditemukan di halaman ini.**\n"
        "Kemungkinan player-nya butuh JavaScript (coba mode browser), "
        "atau halaman memang tidak berisi video."
    )


# --------------------------------------------------------------------------- #
# Unduh
# --------------------------------------------------------------------------- #
def safe_filename(url: str, index: int | None = None) -> str:
    raw = unquote(urlparse(url).path.rsplit("/", 1)[-1])
    if not raw:
        raw = f"video{index if index is not None else ''}.mp4"
    name = re.sub(r"[^\w.\-]+", "_", raw).strip("._") or "video.mp4"
    if not name.lower().endswith(tuple("." + e for e in MEDIA_EXTS)):
        name += ".mp4"
    return name


def download_media(
    session: requests.Session,
    url: str,
    dest_path: str,
    retries: int = 3,
    progress_cb=None,
) -> str | None:
    """Unduh satu file media ke `dest_path` dengan resume + retry.

    `progress_cb(done, total)` dipanggil maksimal ~1x/detik (dari thread ini).
    Return path hasil, atau None bila gagal.
    """
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)) or ".", exist_ok=True)
    tmp = dest_path + ".part"
    have = os.path.getsize(tmp) if os.path.exists(tmp) else 0
    last_cb = 0.0

    def _cb(done: int, total: int):
        nonlocal last_cb
        if not progress_cb:
            return
        now = time.monotonic()
        if now - last_cb < 1.0 and (not total or done < total):
            return
        last_cb = now
        try:
            progress_cb(done, total)
        except Exception:  # noqa: BLE001
            pass

    for attempt in range(1, retries + 1):
        try:
            headers = {}
            if have:
                headers["Range"] = f"bytes={have}-"

            with session.get(url, stream=True, timeout=60, headers=headers) as resp:
                if resp.status_code == 416:
                    if os.path.exists(tmp):
                        os.remove(tmp)
                    have = 0
                    continue
                resp.raise_for_status()

                if have and resp.status_code == 200:
                    have = 0

                total = int(resp.headers.get("Content-Length", 0)) + have
                done = have
                with open(tmp, "ab" if have else "wb") as fh:
                    for chunk in resp.iter_content(chunk_size=1 << 16):
                        if not chunk:
                            continue
                        fh.write(chunk)
                        done += len(chunk)
                        _cb(done, total)

            os.replace(tmp, dest_path)
            size = os.path.getsize(dest_path)
            _cb(size, size)
            return dest_path

        except (requests.RequestException, OSError):
            have = os.path.getsize(tmp) if os.path.exists(tmp) else 0
            if attempt < retries:
                time.sleep(2 * attempt)

    return None


def download_hls(url: str, dest_path: str, timeout: int = 600) -> str | None:
    """Unduh stream HLS (.m3u8) menjadi mp4 memakai ffmpeg."""
    if not shutil.which("ffmpeg"):
        return None
    os.makedirs(os.path.dirname(os.path.abspath(dest_path)) or ".", exist_ok=True)
    cmd = [
        "ffmpeg", "-y",
        "-user_agent", USER_AGENT,
        "-i", url,
        "-c", "copy",
        "-bsf:a", "aac_adtstoasc",
        dest_path,
    ]
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout
        )
        if proc.returncode == 0 and os.path.exists(dest_path) and os.path.getsize(dest_path) > 0:
            return dest_path
    except (subprocess.SubprocessError, OSError):
        pass
    return None
