#!/usr/bin/env python3
"""Helper menyiapkan cookie UC Drive untuk botik.

Pakai:
    python uc_cookie_helper.py drive.ucweb.com_cookies.txt

Hasil:
    - uc_cookies.txt  (siap dipakai lokal, domain sudah dinormalkan)
    - baris base64    (tempel ke env UC_COOKIES_B64 di Railway)

Kenapa perlu dinormalkan:
    Bot memanggil API di m-intldrive.ucweb.com, tapi kamu login di
    drive.ucweb.com. Cookie yang diexport sebagai host-only (tanpa titik
    di depan domain) TIDAK dikirim ke subdomain lain, jadi request ke API
    tetap dianggap belum login. Skrip ini melebarkan domainnya ke
    .ucweb.com supaya cookie ikut terkirim.
"""
import base64
import os
import sys

TARGET_DOMAIN = ".ucweb.com"
OUT_FILE = "uc_cookies.txt"


def parse_line(line):
    """Parse satu baris Netscape cookie. None kalau bukan baris cookie valid."""
    raw = line.rstrip("\n")
    http_only = raw.startswith("#HttpOnly_")
    if http_only:
        raw = raw[len("#HttpOnly_"):]
    parts = raw.split("\t")
    if len(parts) != 7:
        return None
    return {
        "http_only": http_only,
        "domain": parts[0],
        "include_sub": parts[1],
        "path": parts[2],
        "secure": parts[3],
        "expires": parts[4],
        "name": parts[5],
        "value": parts[6],
    }


def main():
    if len(sys.argv) < 2:
        print(__doc__)
        return 1

    src = sys.argv[1]
    if not os.path.exists(src):
        print(f"[!] File tidak ditemukan: {src}")
        return 1

    kept = []
    skipped = 0
    with open(src, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            if not line.strip():
                continue
            # Baris komentar biasa dilewati, tapi #HttpOnly_ itu data cookie.
            if line.startswith("#") and not line.startswith("#HttpOnly_"):
                continue
            cookie = parse_line(line)
            if not cookie:
                continue
            if "ucweb.com" not in cookie["domain"]:
                skipped += 1
                continue
            # Semua cookie ucweb.com dilebarkan ke .ucweb.com. Cookie yang
            # discope ke .drive.ucweb.com pun TIDAK terkirim ke
            # m-intldrive.ucweb.com, padahal API-nya di sana.
            cookie["domain"] = TARGET_DOMAIN
            cookie["include_sub"] = "TRUE"
            kept.append(cookie)

    if not kept:
        print("[!] Tidak ada cookie ucweb.com di file itu.")
        print("    Pastikan kamu export saat sedang login di drive.ucweb.com.")
        return 1

    lines = ["# Netscape HTTP Cookie File"]
    for c in kept:
        prefix = "#HttpOnly_" if c["http_only"] else ""
        lines.append("\t".join([
            prefix + c["domain"], c["include_sub"], c["path"],
            c["secure"], c["expires"], c["name"], c["value"],
        ]))
    content = "\n".join(lines) + "\n"

    with open(OUT_FILE, "w", encoding="utf-8") as f:
        f.write(content)
    os.chmod(OUT_FILE, 0o600)

    print(f"[ok] {len(kept)} cookie ucweb.com disimpan ke {OUT_FILE}")
    if skipped:
        print(f"     ({skipped} cookie domain lain dilewati)")
    print()
    print("Cookie yang terbawa:")
    for c in kept:
        print(f"  - {c['name']}  (domain {c['domain']})")
    print()
    print("Base64 untuk env UC_COOKIES_B64 (satu baris, tanpa spasi):")
    print()
    print(base64.b64encode(content.encode()).decode())
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
