"""Bölgeleri `sira.txt` sırasıyla TEK TEK işler: indir → parçala → imzala → R2'ye yükle → yerel kopyayı sil.

Kesilirse aynı komut kaldığı bölgeden sürer (durum: <cikti>/durum.json). Bir adım başarısız olursa durur; sonraki
bölgeye geçmez. Diske sığmayacak bölge atlanır ve bildirilir. R2 anahtarı (R2_HESAP, R2_KIMLIK, R2_GIZLI) ortamda
yoksa yalnızca üretir, yüklemez ve üretilen parçaları silmez.

  python sirali_uret.py --cikti D:/rota-uretim --planetiler planetiler.jar --java java.exe --gizli katalog.pem --bolum turkiye
  --plan : hiçbir şey indirmeden sırayı, boyutları ve sığmayanları yazar
  --adet 3 : en çok üç bölge işleyip durur
  --bolge us/texas : sıraya bakmadan yalnızca bu bölge
  --imzasiz : kataloğa dokunmadan yalnızca parçaları yükler. İmza anahtarı olmayan üretim sunucusu içindir; katalog
              sonra anahtarın bulunduğu bilgisayarda group.json dosyalarından imzalanır.
  --liste avrupa : bölümün bölgelerini JSON olarak yazar; --eksik ile son 14 günde R2'ye yüklenmiş olanlar atlanır
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import ctypes
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
INDEX = "https://download.geofabrik.de/index-v1.json"
REGIONS = HERE / "bolgeler.json"      # sira.txt bölgelerinin sınırları; kaynak_kes.py kullanır
PUBLIC = "https://map.iyicode.com/v2"
# Ölçü: Türkiye'de ara dosyalar kaynağın 6 katını geçti
DISK_FACTOR = 8
DISK_KEEP = 8_000_000_000
RAM_MIN = 2_000_000_000
COUNTRY = {"britain-and-ireland": "GB", "kosovo": "XK", "comores": "KM", "guadeloupe": "GP", "martinique": "MQ", "mayotte": "YT", "reunion": "RE"}
AGENT = {"User-Agent": "map-piece-builder/1.0"}


def log(s: str) -> None:
    print(time.strftime("%H:%M ") + s, flush=True)


def free_ram() -> int:
    if os.name != "nt":
        return os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE")

    class Status(ctypes.Structure):
        _fields_ = [("size", ctypes.c_ulong), ("load", ctypes.c_ulong)] + [(n, ctypes.c_ulonglong) for n in "total free pt pf vt vf ve".split()]
    s = Status()
    s.size = ctypes.sizeof(s)
    ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s))
    return s.free


def fetch(url: str) -> bytes:
    """Küçük dosyayı indirir; anlık ağ kopmasında aralıklı olarak yeniden dener."""
    for attempt in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=AGENT), timeout=60) as r:
                return r.read()
        except OSError:
            if attempt == 4:
                raise
            time.sleep(15 * (attempt + 1))
    raise AssertionError


def published(rid: str) -> bool:
    """Bölge son günlerde yüklenmiş mi. group.json en son konduğu için varlığı yüklemenin bittiğini gösterir."""
    for back in range(14):
        day = time.strftime("%Y%m%d", time.gmtime(time.time() - back * 86400))
        url = f"{PUBLIC}/{rid.replace('/', '-')}/{day}/group.json"
        try:
            with urllib.request.urlopen(urllib.request.Request(url, method="HEAD", headers=AGENT), timeout=30):
                return True
        except OSError:
            continue    # 404 ya da ulaşılamadı: yok sayılır, en kötü yeniden üretilir
    return False


def region_index(home: Path) -> dict[str, dict]:
    f = REGIONS if os.environ.get("KAYNAK") else home / "geofabrik.json"
    if f != REGIONS and (not f.exists() or time.time() - f.stat().st_mtime > 7 * 86400):
        f.write_bytes(fetch(INDEX))
    return {x["properties"]["id"]: x["properties"] for x in json.loads(f.read_text(encoding="utf-8"))["features"]}


def sizes_of(home: Path, urls: dict[str, str]) -> dict[str, int]:
    """Kaynak boyutları. Sunucuyu yormamak için teker teker, aralıklı sorulur ve bir hafta saklanır."""
    f = home / "boyutlar.json"
    if os.environ.get("KAYNAK"):    # kaynak önceden kesilip konmuştur
        return {k: (home / "kaynak" / f"{k.replace('/', '-')}-latest.osm.pbf").stat().st_size for k in urls}
    known = json.loads(f.read_text()) if f.exists() and time.time() - f.stat().st_mtime < 7 * 86400 else {}
    for rid, url in urls.items():
        if rid in known:
            continue
        for attempt in range(4):
            try:
                with urllib.request.urlopen(urllib.request.Request(url, method="HEAD", headers=AGENT), timeout=30) as r:
                    known[rid] = int(r.headers["Content-Length"])
                break
            except OSError:
                if attempt == 3:
                    raise
                time.sleep(20 * (attempt + 1))
        f.write_text(json.dumps(known))
        time.sleep(1)
    return {k: known[k] for k in urls}


def sections(index: dict[str, dict]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    now: list[str] = []
    for line in (HERE / "sira.txt").read_text(encoding="utf-8").splitlines():
        if line.startswith("["):
            now = out.setdefault(line.strip("[] \r"), [])
        elif not line.startswith("#"):
            for w in line.split():
                now += sorted(i for i in index if i.startswith(w[:-1])) if w.endswith("*") else [w]
    bad = [w for l in out.values() for w in l if w.lstrip("!") not in index]
    if bad:
        sys.exit(f"Geofabrik'te olmayan bölge: {bad}")
    return out


def group_file(home: Path, rid: str, p: dict) -> Path:
    slug = rid.replace("/", "-")
    ready = HERE / "gruplar" / f"{slug}.json"
    if ready.exists():
        return ready
    codes = p.get("iso3166-1:alpha2") or sorted({c.split("-")[0] for c in p.get("iso3166-2") or []})
    f = home / "gruplar" / f"{slug}.json"
    f.parent.mkdir(exist_ok=True)
    f.write_text(json.dumps({"id": slug, "country": COUNTRY.get(rid) or (codes[0] if len(codes) == 1 else ""), "names": {"en": p["name"]}},
                            ensure_ascii=False), encoding="utf-8")
    return f


def download(url: str, to: Path, rate: str) -> None:
    """Yarım dosyayı sürdürür; bitince Geofabrik'in MD5 özetiyle karşılaştırır."""
    part = to.with_suffix(".part")
    subprocess.run(["curl", "-fsSL", "--retry", "5", "--retry-connrefused", "--retry-all-errors", "--retry-delay", "10", "--limit-rate", rate, "-C", "-", "-o", str(part), url], check=True)
    want = fetch(url + ".md5").split()[0].decode()
    with part.open("rb") as f:
        got = hashlib.file_digest(f, "md5").hexdigest()
    if got != want:
        part.unlink()   # kaynak indirme sırasında yenilenmiş olabilir; yeniden çalıştırınca baştan iner
        sys.exit(f"İndirilen dosyanın özeti tutmuyor: {to.name}")
    part.replace(to)


def step(*cmd) -> None:
    r = subprocess.run([sys.executable, *map(str, cmd)], cwd=HERE)
    if r.returncode:
        sys.exit(f"DURDU: {Path(cmd[0]).name} ({r.returncode}). Neden giderilince aynı komut kaldığı yerden sürer.")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--cikti", type=Path, required=True)
    p.add_argument("--planetiler", type=Path)
    p.add_argument("--java", default="java")
    p.add_argument("--gizli", type=Path, help="katalog imza anahtarı (depo dışında)")
    p.add_argument("--bolum", action="append", help="yalnızca bu bölüm (yinelenebilir)")
    p.add_argument("--adet", type=int, default=10 ** 6)
    p.add_argument("--hiz", default="8M", help="indirme hız sınırı (curl biçimi)")
    p.add_argument("--plan", action="store_true")
    p.add_argument("--bolge")
    p.add_argument("--imzasiz", action="store_true")
    p.add_argument("--liste")
    p.add_argument("--eksik", action="store_true")
    a = p.parse_args()

    a.cikti.mkdir(parents=True, exist_ok=True)
    source, release = a.cikti / "kaynak", a.cikti / "yayin"
    index = region_index(a.cikti)
    state_file = a.cikti / "durum.json"
    state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {"sira": 4, "bolge": {}}

    def save() -> None:
        tmp = state_file.with_suffix(".yeni")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(state_file)

    parts = sections(index)
    if a.liste:
        ids = [w.lstrip("!") for w in parts[a.liste]]
        if a.eksik:
            with cf.ThreadPoolExecutor(6) as pool:
                ids = [w for w, done in zip(ids, pool.map(published, ids)) if not done]
        print(json.dumps(ids))
        return
    if a.bolge:
        if a.bolge not in index:
            sys.exit(f"Geofabrik'te olmayan bölge: {a.bolge}")
        parts, a.bolum = {"tek": [a.bolge]}, None

    todo: list[tuple[str, int]] = []
    for name, ids in parts.items():
        if a.bolum and name not in a.bolum:
            continue
        known = sizes_of(a.cikti, {w.lstrip("!"): index[w.lstrip("!")]["urls"]["pbf"] for w in ids})
        sizes = [known[w.lstrip("!")] for w in ids]
        rows = sorted(zip(ids, sizes), key=lambda r: (not r[0].startswith("!"), r[1]))
        todo += [(w.lstrip("!"), n) for w, n in rows]
        if a.plan:
            free = shutil.disk_usage(a.cikti).free
            big = [w for w, n in rows if n * DISK_FACTOR + DISK_KEEP > free]
            log(f"[{name}] {len(rows)} bölge, kaynak {sum(sizes) / 1e9:.1f} GB; şu anki boş diske sığmayan: {', '.join(big) or 'yok'}")
    if a.plan:
        return

    if not a.planetiler or not (a.gizli or a.imzasiz):
        sys.exit("--planetiler ve --gizli (ya da --imzasiz) gerekli")
    import valhalla
    tool = Path(valhalla.__file__).parent / "bin" / ("valhalla_build_tiles" + (".exe" if os.name == "nt" else ""))
    if not tool.exists():
        sys.exit(f"DURDU: yol ağı programı yok: {tool}\nVirüs programı karantinaya almış olabilir; karar bilgisayarın sahibinindir.")
    upload = all(os.environ.get(k) for k in ("R2_HESAP", "R2_KIMLIK", "R2_GIZLI"))
    if not upload:
        log("R2 anahtarı yok: yalnızca üretilecek, yüklenmeyecek")

    done, skipped = 0, []
    for rid, size in todo:
        s = state["bolge"].setdefault(rid, {})
        if s.get("yuklendi") or s.get("uretildi") and not upload:
            continue
        if done >= a.adet:
            break
        slug = rid.replace("/", "-")
        if not s.get("uretildi"):
            pbf = source / f"{slug}-latest.osm.pbf"
            need = size * DISK_FACTOR + DISK_KEEP
            if shutil.disk_usage(a.cikti).free < need:
                skipped.append(rid)
                log(f"ATLANDI {rid}: {need / 1e9:.0f} GB boş yer ister")
                continue
            if free_ram() < RAM_MIN:
                sys.exit("DURDU: boş bellek 2 GB'ın altında. Bilgisayar rahatlayınca aynı komutu çalıştırın.")
            log(f"== {rid} ({size / 1e6:.0f} MB)")
            url = index[rid]["urls"]["pbf"]
            if not pbf.exists():
                source.mkdir(exist_ok=True)
                download(url, pbf, a.hiz)
            step(HERE / "parca_uret.py", "--pbf", pbf, "--grup", group_file(a.cikti, rid, index[rid]), "--deniz", source / "water-polygons-split-4326.zip",
                 "--cikti", a.cikti, "--planetiler", a.planetiler, "--java", a.java, "--kaynak", os.environ.get("KAYNAK") or url.replace("-latest.osm.pbf", ".html"), "--ara-sil")
            pbf.unlink()
            s["uretildi"] = time.strftime("%Y-%m-%d")
            save()
        if upload:
            if not a.imzasiz:
                state["sira"] += 1
                save()
                step(HERE / "katalog.py", "imzala", "--gizli", a.gizli, "--sira", state["sira"], "--yayin", release)
            step(HERE / "r2_yukle.py", "--yayin", release, "--grup", slug)
            s["yuklendi"] = time.strftime("%Y-%m-%d")
            save()
            # Katalog her seferinde bütün gruplardan imzalanır: group.json kalır, yüklenmiş büyük dosyalar gider
            for f in (release / slug).rglob("*"):
                if f.suffix == ".map" or f.name == "pieces.json":
                    f.unlink()
        done += 1
        time.sleep(30)
    if a.bolge and skipped:
        sys.exit("Bölge diske sığmadı")
    log(f"Bitti: {done} bölge işlendi" + (f"; diske sığmadığı için atlanan: {', '.join(skipped)}" if skipped else ""))


if __name__ == "__main__":
    main()
