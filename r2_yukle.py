"""Yayın klasörünü R2'ye yükler (S3 imzası, yalnızca standart kütüphane).

Yalnızca `speedmetermap` kovasının `v2/` klasörüne yazar; silme ve ayar değiştirme işlemi yoktur.
Anahtar bu dosyada tutulmaz: R2_HESAP, R2_KIMLIK ve R2_GIZLI ortam değişkenlerinden okunur, ekrana yazılmaz.
Aynı boyda ve aynı özette olan dosya atlanır; yarım kalan yükleme yeniden çalıştırılınca sürer.
Katalog en son yüklenir: parçalar yerinde olmadan uygulama yeni sürümü görmez.

  python r2_yukle.py --yayin D:/rota-uretim/yayin [--grup turkey] [--deneme]
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import http.client
import os
import re
import sys
import time
from pathlib import Path

BUCKET = "speedmetermap"
ROOT = "v2"
# R2 tek istekte 5 GB'a kadar alır; parçalar bunun çok altındadır
LIMIT = 4_000_000_000
NAME = re.compile(r"^(catalog\.json(\.sig)?|sea\.png|[a-z0-9-]+/[0-9]{8}[a-z0-9-]*/(base\.map|pieces\.json|group\.json|[ns]\d\d[ew]\d{3}\.map))$")
TYPES = {".json": "application/json", ".png": "image/png", ".sig": "text/plain"}


def digests(path: Path) -> tuple[str, str]:
    sha, md5 = hashlib.sha256(), hashlib.md5()
    with path.open("rb") as f:
        while block := f.read(1 << 20):
            sha.update(block)
            md5.update(block)
    return sha.hexdigest(), md5.hexdigest()


class R2:
    def __init__(self, account: str, key: str, secret: str):
        if not re.fullmatch(r"[0-9a-f]{32}", account):
            sys.exit("R2_HESAP 32 haneli hesap kimliği olmalı")
        self.host, self.key, self.secret = f"{account}.r2.cloudflarestorage.com", key, secret
        self.conn: http.client.HTTPSConnection | None = None

    def call(self, method: str, name: str, body=None, size: int = 0, sha: str = hashlib.sha256(b"").hexdigest(), extra: dict | None = None):
        now = dt.datetime.now(dt.timezone.utc)
        stamp, day = now.strftime("%Y%m%dT%H%M%SZ"), now.strftime("%Y%m%d")
        path = f"/{BUCKET}/{ROOT}/{name}"
        headers = {"host": self.host, "x-amz-content-sha256": sha, "x-amz-date": stamp, **(extra or {})}
        names = ";".join(sorted(headers))
        canon = "\n".join([method, path, "", *(f"{k}:{headers[k]}" for k in sorted(headers)), "", names, sha])
        scope = f"{day}/auto/s3/aws4_request"
        text = "\n".join(["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canon.encode()).hexdigest()])
        k = ("AWS4" + self.secret).encode()
        for part in (day, "auto", "s3", "aws4_request"):
            k = hmac.new(k, part.encode(), hashlib.sha256).digest()
        sig = hmac.new(k, text.encode(), hashlib.sha256).hexdigest()
        headers["authorization"] = f"AWS4-HMAC-SHA256 Credential={self.key}/{scope}, SignedHeaders={names}, Signature={sig}"
        if method == "PUT":
            headers["content-length"] = str(size)
        if self.conn is None:
            self.conn = http.client.HTTPSConnection(self.host, timeout=120)
        try:
            self.conn.request(method, path, body=body, headers=headers)
            r = self.conn.getresponse()
            data = r.read()
        except Exception:
            self.close()
            raise
        return r.status, {k.lower(): v for k, v in r.getheaders()}, data

    def close(self) -> None:
        if self.conn:
            self.conn.close()
        self.conn = None

    def upload(self, name: str, path: Path) -> bool:
        """Dosyayı koyar; zaten aynısı varsa False döner."""
        size = path.stat().st_size
        if size > LIMIT:
            sys.exit(f"Dosya tek istek için büyük: {name}")
        sha, md5 = digests(path)
        for attempt in range(5):
            try:
                status, h, _ = self.call("HEAD", name)
                if status == 200 and int(h.get("content-length", -1)) == size and h.get("etag", "").strip('"') == md5:
                    return False
                if status in (401, 403):
                    sys.exit(f"Anahtar kabul edilmedi ({status}). Yetki: yalnızca {BUCKET}, Object Read & Write")
                if status not in (200, 404):
                    raise OSError(f"HEAD {status}")
                # Sürümlü dosyalar hiç değişmez; katalog kısa süre önbellekte kalır
                cache = "public, max-age=300" if name.startswith("catalog.") else "public, max-age=31536000, immutable"
                extra = {"content-type": TYPES.get(path.suffix, "application/octet-stream"), "cache-control": cache}
                with path.open("rb") as f:
                    status, h, data = self.call("PUT", name, f, size, sha, extra)
                if status == 200 and h.get("etag", "").strip('"') == md5:
                    return True
                if status in (401, 403):
                    sys.exit(f"Yazma izni yok ({status})")
                raise OSError(f"PUT {status} {data[:200]!r}")
            except (OSError, http.client.HTTPException) as e:
                self.close()
                if attempt == 4:
                    sys.exit(f"Yüklenemedi: {name}: {e}")
                time.sleep(2 ** attempt * 2)
        return False


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--yayin", type=Path, required=True)
    p.add_argument("--grup", action="append", help="yalnızca bu grup (yinelenebilir)")
    p.add_argument("--deneme", action="store_true", help="yüklemeden listeler")
    a = p.parse_args()

    files = []
    for f in sorted(a.yayin.rglob("*")):
        name = f.relative_to(a.yayin).as_posix()
        if not f.is_file() or (a.grup and "/" in name and name.split("/")[0] not in a.grup):
            continue
        if not NAME.match(name):
            sys.exit(f"Beklenmeyen dosya, yükleme durduruldu: {name}")
        files.append((name.startswith("catalog.") + (f.name == "group.json") / 2, name.endswith(".sig"), name, f))
    files.sort()
    total = sum(f.stat().st_size for *_, f in files)
    print(f"{len(files)} dosya, {total / 1e6:.1f} MB -> {BUCKET}/{ROOT}/", flush=True)
    if a.deneme:
        return
    try:
        r2 = R2(os.environ["R2_HESAP"], os.environ["R2_KIMLIK"], os.environ["R2_GIZLI"])
    except KeyError as e:
        sys.exit(f"Ortam değişkeni eksik: {e.args[0]}")
    sent = skipped = done = 0
    for i, (*_, name, f) in enumerate(files, 1):
        new = r2.upload(name, f)
        sent, skipped, done = sent + new, skipped + (not new), done + f.stat().st_size
        if i % 10 == 0 or i == len(files):
            print(f"  {i}/{len(files)}  {done / 1e6:.0f}/{total / 1e6:.0f} MB", flush=True)
    print(f"Bitti: {sent} yüklendi, {skipped} zaten vardı")


if __name__ == "__main__":
    main()
