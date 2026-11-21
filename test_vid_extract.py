#!/usr/bin/env python3
"""Uji lokal vid_extract.py dengan mock server (tanpa internet)."""
import json
import os
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import vid_extract as ve

FAKE_MP4 = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 4096


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        if self.path.startswith("/wp-json/wp/v2/posts"):
            # Simulasi origin mati untuk post "down"
            if "slug=down" in self.path:
                self.send_response(522)
                self.send_header("Content-Type", "text/html")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = json.dumps([{
                "id": 123,
                "slug": "prank-stright",
                "link": "/prank-stright/",
                "title": {"rendered": "Prank Stright &#8211; test"},
                "date": "2026-11-20T10:00:00",
                "meta": {
                    "duration": 155,
                    "video_url": "/videos/real.mp4",
                    "tracking_url": "/videos/broken.mp4",
                    "thumb": "/img/t.jpg",
                },
                "content": {"rendered": "<p>halo</p><a href='/videos/broken.mp4'>mirror</a>"},
                "excerpt": {"rendered": ""},
            }]).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=UTF-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif self.path == "/prank-stright/":
            body = b"<html><head><title>t</title></head><body><video><source src='/videos/real.mp4'></video></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif self.path == "/videos/real.mp4":
            rng = self.headers.get("Range")
            start = 0
            if rng and rng.startswith("bytes="):
                start = int(rng.split("=")[1].split("-")[0] or 0)
            chunk = FAKE_MP4[start:]
            self.send_response(206 if rng else 200)
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(len(chunk)))
            self.end_headers()
            self.wfile.write(chunk)

        elif self.path == "/down/":
            self.send_response(522)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "0")
            self.end_headers()

        else:  # broken.mp4 & lain-lain
            self.send_response(404)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", "0")
            self.end_headers()


def run():
    srv = HTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, port


def main():
    srv, port = run()
    base = f"http://127.0.0.1:{port}"
    page = f"{base}/prank-stright/"

    print("=== 1. extract() ===")
    s = ve.build_session()
    res = ve.extract(s, page)
    print("  ok      :", res["ok"])
    print("  sources :", res["sources"])
    print("  videos  :", res["videos"])
    print("  invalid :", [i["url"] for i in res["invalid"]])
    print("  title   :", res["meta"].get("title"))
    print("  duration:", res["meta"].get("duration"))

    assert res["ok"] is True, "extract gagal"
    assert any("/videos/real.mp4" in v for v in res["videos"]), "video_url tidak ketemu"
    assert not any("broken" in v for v in res["videos"]), "URL rusak lolos verifikasi"
    assert len(res["invalid"]) == 1, "URL rusak seharusnya ditolak"

    print("\n=== 2. pick_best_video() ===")
    best = ve.pick_best_video(res["videos"])
    print("  best:", best)
    assert best.endswith("real.mp4")

    print("\n=== 3. download_media() + resume ===")
    tmpdir = tempfile.mkdtemp()
    dest = os.path.join(tmpdir, "out.mp4")
    progress = []
    path = ve.download_media(s, best, dest, progress_cb=lambda d, t: progress.append((d, t)))
    print("  path:", path)
    print("  size:", os.path.getsize(path), "bytes")
    print("  progress calls:", len(progress))
    assert path and os.path.getsize(path) == len(FAKE_MP4)

    print("\n=== 4. describe_failure() ===")
    for st in (522, 404, 403):
        msg = ve.describe_failure({"page": page, "meta": {"http_status": st}})
        print(f"  {st}: {msg.splitlines()[0]}")

    print("\n=== 5. safe_filename() ===")
    print(" ", ve.safe_filename("https://cdn.x.com/a/b/My%20Video%20Final.mp4"))
    print(" ", ve.safe_filename("https://cdn.x.com/stream/index.m3u8"))

    print("\n=== 6. short-circuit saat origin mati (522) ===")
    t0 = time.time()
    res_down = ve.extract(ve.build_session(), f"{base}/down/")
    elapsed = time.time() - t0
    print(f"  ok={res_down['ok']} status={res_down['meta'].get('http_status')} "
          f"waktu={elapsed:.2f}s sources={res_down['sources']}")
    assert res_down["ok"] is False
    assert res_down["meta"]["http_status"] == 522
    assert "browser" not in res_down["sources"], "browser tidak boleh dipanggil saat origin mati"
    assert elapsed < 5, f"harus short-circuit cepat, tapi {elapsed:.1f}s"
    print("  pesan:", ve.describe_failure(res_down).splitlines()[0])

    srv.shutdown()
    print("\n✅ SEMUA TES LULUS")


if __name__ == "__main__":
    main()
