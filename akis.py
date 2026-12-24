#!/usr/bin/env python3
"""Büyük bir dosyayı diske yazmadan standart çıktıya akıtır; bağlantı koparsa kaldığı bayttan sürer.

osmium, adres verilince dosyayı `curl -g <adres>` ile okur ve kopmada sürdüremez. kaynak_kes.py bu betiği
`curl` adıyla osmium'un önüne koyar. Dosya bu arada değişirse (ETag) durur.
"""
import os
import sys
import time
import urllib.error
import urllib.request

url = sys.argv[-1]
at, tag, size, fails = 0, None, None, 0
while size is None or at < size:
    try:
        h = {"User-Agent": "map-piece-builder/1.0"} | ({"Range": f"bytes={at}-", "If-Match": tag} if at else {})
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=60) as r:
            if at and r.status != 206:
                sys.exit("sunucu kaldığı yerden sürdürmüyor")
            if size is None:
                size, tag = int(r.headers["Content-Length"]), r.headers.get("ETag")
                if not tag:
                    sys.exit("sunucu ETag vermiyor")
            while b := r.read(1 << 20):
                try:
                    sys.stdout.buffer.write(b)
                except BrokenPipeError:     # okuyan yeterince aldı
                    os._exit(0)
                at += len(b)
                fails = 0
        if at < size:
            raise OSError("bağlantı erken kapandı")
    except urllib.error.HTTPError as e:
        if e.code < 500:
            sys.exit(f"{url}: HTTP {e.code}")
        err = e
    except OSError as e:
        err = e
    else:
        break
    fails += 1
    if fails > 8:
        sys.exit(f"{url}: {err}")
    print(f"akış koptu ({at / 1e9:.1f} GB): {err}; sürdürülüyor", file=sys.stderr, flush=True)
    time.sleep(5 * fails)
sys.stdout.buffer.flush()
