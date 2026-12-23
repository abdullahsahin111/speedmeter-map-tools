"""Rota ekranı için çevrimdışı bölge paketi üretir.

Girdi : lisanslı bir .osm.pbf kesiti + bölge tanımı (bolgeler/*.json)
Çıktı : <id>-<sürüm>.rota  (map.pmtiles + roads.tar + LICENSES.txt + manifest.json)
        <id>-<sürüm>.katalog.json (katalog girdisi: boyut, SHA-256)

Harita ve yol ağı AYNI kırpılmış kesitten üretilir. Ayrıntı: README.md
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import shutil
import struct
import subprocess
import sys
import sysconfig
import tarfile
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
FORMAT = 1          # paket biçimi (manifest.format)
SCHEMA = 1          # harita şeması; uygulamadaki stil bu sürümü bekler
RESOURCES = 1       # uygulamadaki yerel yazı/simge kaynaklarının sürümü
PLANETILER_SHA256 = {"0.11.2": "ef972d7ce4688c182fe05399dbebc877cb23ea38467f91454f61c9d95fb32248"}
CHUNK = 1 << 20

# Uygulamadaki lisans penceresi bütün dillerde İngilizcedir
LICENSES = """The map and road data in this package is derived from OpenStreetMap.
© OpenStreetMap contributors - https://www.openstreetmap.org/copyright
The data is available under the Open Database License (ODbL) 1.0: https://opendatacommons.org/licenses/odbl/1-0/
Anyone who distributes or modifies the database in this package must comply with the ODbL
(attribution, share-alike, keeping the derived database open).

Built with: Planetiler (Apache-2.0), Valhalla (MIT), osmium/pyosmium (BSD-2-Clause / BSL-1.0).
Source extract: {source}
Source SHA-256: {sha}
Data date: {date}
"""


def log(msg: str) -> None:
    print(f"[rota-paket] {msg}", flush=True)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while b := f.read(CHUNK):
            h.update(b)
    return h.hexdigest()


def tool_env() -> dict[str, str]:
    """Windows'ta Valhalla araçlarının DLL'leri pyvalhalla.libs klasöründedir; PATH'e eklenir."""
    libs = Path(sysconfig.get_paths()["purelib"]) / "pyvalhalla.libs"
    return dict(os.environ, PATH=f"{libs}{os.pathsep}{os.environ.get('PATH', '')}") if libs.is_dir() else dict(os.environ)


def run(cmd: list[str], logfile: Path) -> None:
    log(" ".join(Path(c).name if i == 0 else c for i, c in enumerate(cmd))[:160])
    with logfile.open("w", encoding="utf-8") as out:
        code = subprocess.run(cmd, stdout=out, stderr=subprocess.STDOUT, env=tool_env()).returncode
    if code:
        tail = logfile.read_text(encoding="utf-8", errors="replace")[-3000:]
        sys.exit(f"HATA ({code}): {cmd[0]}\n{tail}\nTam günlük: {logfile}")


# ------------------------------------------------------------------ 1. kesit

def crop(src: Path, dst: Path, bbox: list[float]) -> str:
    """Kutuya değen yolları TAM olarak (bütün düğümleriyle) alır; yol ağı kenarda kopmaz."""
    import osmium

    w, s, e, n = bbox
    inside = osmium.IdTracker()
    for o in osmium.FileProcessor(str(src), osmium.osm.NODE):
        if o.location.valid() and w <= o.location.lon <= e and s <= o.location.lat <= n:
            inside.add_node(o.id)
    ways: set[int] = set()
    for o in osmium.FileProcessor(str(src), osmium.osm.WAY).with_filter(osmium.filter.EmptyTagFilter()):
        if inside.contains_any_references(o):
            ways.add(o.id)
    with osmium.BackReferenceWriter(str(dst), ref_src=str(src), overwrite=True, remove_tags=False) as out:
        # Etiketsiz düğümler tek tek gezilmez; gerekenleri yazıcı, yolların başvurusundan ekler
        for o in osmium.FileProcessor(str(src)).with_filter(osmium.filter.EmptyTagFilter()):
            if o.is_node():
                if o.location.valid() and w <= o.location.lon <= e and s <= o.location.lat <= n:
                    out.add(o)
            elif o.is_way():
                if o.id in ways:
                    out.add(o)
            elif o.is_relation() and o.tags.get("type") in ("multipolygon", "restriction"):
                if any(m.type == "w" and m.ref in ways for m in o.members):
                    out.add(o)
    h = osmium.io.Reader(str(src)).header()
    return h.get("osmosis_replication_timestamp") or ""


# ------------------------------------------------------------------ 2. deniz

def sea(pbf: Path, dst: Path, bbox: list[float]) -> int:
    """Denizi kesitteki natural=coastline çizgilerinden kurar (OSM kuralı: kara solda, su sağda)."""
    import osmium
    from shapely.geometry import LineString, MultiLineString, box, mapping
    from shapely.ops import polygonize, unary_union

    frame = box(*bbox)
    lines = []
    for o in osmium.FileProcessor(str(pbf)).with_locations():
        if o.is_way() and o.tags.get("natural") == "coastline":
            pts = [(nd.lon, nd.lat) for nd in o.nodes if nd.location.valid()]
            if len(pts) > 1:
                lines.append(LineString(pts))
    feats = []
    if lines:
        clipped = unary_union([l.intersection(frame) for l in lines])
        cells = list(polygonize(unary_union([clipped, frame.boundary])))
        # Her hücre: sınırındaki sahil parçalarının sağında mı solunda mı?
        votes = [0.0] * len(cells)
        eps = 2e-6
        from shapely.geometry import Point
        from shapely.strtree import STRtree
        tree = STRtree(cells)
        for l in lines:
            c = list(l.coords)
            for (x1, y1), (x2, y2) in zip(c, c[1:]):
                d = ((x2 - x1) ** 2 + (y2 - y1) ** 2) ** 0.5
                if d == 0:
                    continue
                mx, my = (x1 + x2) / 2, (y1 + y2) / 2
                nx, ny = (y2 - y1) / d, -(x2 - x1) / d      # sağ normal
                for sign in (1, -1):
                    pt = Point(mx + sign * nx * eps, my + sign * ny * eps)
                    for i in tree.query(pt, predicate="within"):
                        votes[i] += sign * d
        for cell, v in zip(cells, votes):
            if v > 0:
                feats.append({"type": "Feature", "properties": {"kind": "sea"}, "geometry": mapping(cell)})
    if not feats:       # Planetiler boş kaynağı sorun etmesin: kapsam dışında, süzülen tek öğe
        feats.append({"type": "Feature", "properties": {"kind": "none"}, "geometry": mapping(box(0, 0, 1e-6, 1e-6))})
    dst.write_text(json.dumps({"type": "FeatureCollection", "features": feats}), encoding="utf-8")
    return sum(f["properties"]["kind"] == "sea" for f in feats)


# ------------------------------------------------------------------ 3. harita

def tiles(java: str, jar: Path, pbf: Path, sea_file: Path, out: Path, work: Path, region: dict, ram: str) -> None:
    w, s, e, n = region["bbox"]
    run([
        java, f"-Xmx{ram}", "-jar", str(jar), "generate-custom", f"--schema={HERE / 'harita-semasi.yml'}",
        f"--osm_path={pbf}", f"--sea_path={sea_file}", f"--output={out}", f"--tmpdir={work / 'planetiler'}",
        f"--bounds={w},{s},{e},{n}", f"--maxzoom={region.get('maxzoom', 14)}", "--force", "--download=false",
    ], work / "planetiler.log")


def pmtiles_info(path: Path) -> dict:
    with path.open("rb") as f:
        h = f.read(127)
    if h[:7] != b"PMTiles" or h[7] != 3:
        sys.exit("HATA: PMTiles v3 dosyası üretilmedi")
    w, s, e, n = (v / 1e7 for v in struct.unpack_from("<4i", h, 102))
    return {"minzoom": h[100], "maxzoom": h[101], "bounds": [w, s, e, n]}


# ------------------------------------------------------------------ 4. yol ağı

def roads(pbf: Path, out: Path, work: Path, jobs: int) -> str:
    import valhalla

    bindir = Path(valhalla.__file__).parent / "bin"
    exe = ".exe" if os.name == "nt" else ""
    tool = lambda name: str(bindir / f"{name}{exe}") if (bindir / f"{name}{exe}").exists() else name
    tile_dir = work / "valhalla"
    shutil.rmtree(tile_dir, ignore_errors=True)
    tile_dir.mkdir(parents=True)
    from valhalla.config import get_config
    cfg = get_config(tile_extract="", tile_dir=str(tile_dir), verbose=True)
    cfg["mjolnir"]["tile_extract"] = str(out)
    cfg["mjolnir"]["admin"] = str(work / "admin.sqlite")
    cfg["mjolnir"]["timezone"] = ""
    cfg["mjolnir"]["concurrency"] = jobs
    # Ülke bilgisi (sağ/sol trafik) yalnızca kesitte tam idari sınır varsa bulunur
    cfg["mjolnir"]["data_processing"]["use_admin_db"] = True
    cfg_file = work / "valhalla.json"
    cfg_file.write_text(json.dumps(cfg), encoding="utf-8")
    run([tool("valhalla_build_admins"), "-c", str(cfg_file), str(pbf)], work / "valhalla-admin.log")
    run([tool("valhalla_build_tiles"), "-c", str(cfg_file), str(pbf)], work / "valhalla.log")
    run([sys.executable, "-m", "valhalla.valhalla_build_extract", "-c", str(cfg_file), "-O", "-v"], work / "valhalla-tar.log")
    with tarfile.open(out) as t:
        first = next(m for m in t if m.name.endswith(".gph"))
        head = t.extractfile(first).read(32)
    return head[16:32].split(b"\0")[0].decode("ascii")


def smoke_route(tar: Path, work: Path, region: dict) -> dict:
    """Paketteki yol ağında kutunun içinde gerçek bir otomobil rotası hesaplanabildiğini sınar."""
    import valhalla
    from valhalla.config import get_config

    cfg = get_config(tile_extract=str(tar), tile_dir="", verbose=False)
    actor = valhalla.Actor(cfg)
    w, s, e, n = region["bbox"]
    pts = region.get("test") or [[w + (e - w) * .8, s + (n - s) * .3], [w + (e - w) * .3, s + (n - s) * .7]]
    q = {"locations": [{"lon": x, "lat": y, "search_cutoff": 5000} for x, y in pts], "costing": "auto", "units": "kilometers"}
    r = actor.route(q)["trip"]["summary"]
    return {"from": pts[0], "to": pts[1], "km": round(r["length"], 2), "min": round(r["time"] / 60, 1)}


# ------------------------------------------------------------------ 5. paket

def pack(files: dict[str, Path], manifest: dict, out: Path) -> None:
    out.unlink(missing_ok=True)
    stamp = (1980, 1, 1, 0, 0, 0)       # aynı girdi aynı baytları üretsin
    with zipfile.ZipFile(out, "w", allowZip64=True) as z:
        def entry(name: str) -> zipfile.ZipInfo:
            i = zipfile.ZipInfo(name, stamp)
            i.compress_type = zipfile.ZIP_DEFLATED
            return i
        z.writestr(entry("manifest.json"), json.dumps(manifest, ensure_ascii=False, indent=2))
        for name, path in files.items():
            info = entry(name)
            info.file_size = path.stat().st_size
            with path.open("rb") as src, z.open(info, "w") as dst:
                shutil.copyfileobj(src, dst, CHUNK)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--pbf", type=Path, required=True, help="lisanslı .osm.pbf kesiti")
    p.add_argument("--bolge", type=Path, required=True, help="bölge tanımı (json)")
    p.add_argument("--cikti", type=Path, required=True, help="çıktı klasörü (depo dışında tutun)")
    p.add_argument("--planetiler", type=Path, required=True, help="planetiler.jar")
    p.add_argument("--java", default="java", help="Java 25+ (Planetiler 0.11 gerektirir)")
    p.add_argument("--surum", help="paket sürümü; varsayılan: veri tarihi (YYYYAAGG)")
    p.add_argument("--url", default="", help="paketin yayımlanacağı HTTPS adresi (katalog girdisi için)")
    p.add_argument("--kaynak", default="", help="kesitin alındığı yer (lisans notuna yazılır)")
    p.add_argument("--ram", default="1500m", help="Planetiler belleği")
    p.add_argument("--is", dest="jobs", type=int, default=2, help="Valhalla iş parçacığı sayısı")
    p.add_argument("--devam", action="store_true", help="aynı girdiyle yarım kalan üretimde hazır kesit ve haritayı kullan")
    a = p.parse_args()

    region = json.loads(a.bolge.read_text(encoding="utf-8"))
    out: Path = a.cikti.resolve()
    work = out / "ara" / region["id"]
    work.mkdir(parents=True, exist_ok=True)
    jar_sha = sha256(a.planetiler)
    ptver = next((v for v, s in PLANETILER_SHA256.items() if s == jar_sha), None)
    if ptver is None:
        sys.exit("HATA: planetiler.jar bilinen bir sürüm değil (PLANETILER_SHA256 listesine bakın)")

    log("1/5 kesit kırpılıyor")
    pbf = work / "kesit.osm.pbf"
    pm = work / "map.pmtiles"
    # Tarih notu yalnızca harita da bittikten sonra yazılır: yarım dosya yeniden kullanılmaz
    done = work / "harita-hazir.txt"
    reuse = a.devam and done.exists()
    if not reuse:
        done.unlink(missing_ok=True)
    ts = done.read_text() if reuse else crop(a.pbf, pbf, region["bbox"])
    date = ts[:10] or dt.date.today().isoformat()
    version = a.surum or date.replace("-", "")
    if not reuse:
        log("2/5 deniz alanları")
        log(f"    {sea(pbf, work / 'deniz.geojson', region['bbox'])} deniz çokgeni")
        log("3/5 harita (PMTiles)")
        tiles(a.java, a.planetiler, pbf, work / "deniz.geojson", pm, work, region, a.ram)
        done.write_text(ts)
    info = pmtiles_info(pm)
    log("4/5 yol ağı (Valhalla)")
    tar = work / "roads.tar"
    engine = roads(pbf, tar, work, a.jobs)
    test = smoke_route(tar, work, region)
    log(f"    örnek rota: {test['km']} km, {test['min']} dk")

    log("5/5 paket")
    lic = work / "LICENSES.txt"
    lic.write_text(LICENSES.format(source=a.kaynak or a.pbf.name, sha=sha256(a.pbf), date=date), encoding="utf-8")
    files = {"map.pmtiles": pm, "roads.tar": tar, "LICENSES.txt": lic}
    # Kapsam: istenen kutu ile üretilen dosyanın gerçek sınırlarının kesişimi
    b, c = region["bbox"], info["bounds"]
    cover = [max(b[0], c[0]), max(b[1], c[1]), min(b[2], c[2]), min(b[3], c[3])]
    manifest = {
        "format": FORMAT, "id": region["id"], "version": version,
        "country": region["country"], "countryName": region["countryName"], "name": region["name"],
        "coverage": cover, "dataDate": date,
        "map": {"schema": SCHEMA, "minzoom": info["minzoom"], "maxzoom": info["maxzoom"]},
        "routing": {"engine": "valhalla", "tiles": engine},
        "resources": RESOURCES,
        "attribution": "© OpenStreetMap contributors",
        "license": "ODbL-1.0",
        "tools": {"planetiler": ptver, "valhalla": engine},
        "files": {n: {"size": f.stat().st_size, "sha256": sha256(f)} for n, f in files.items()},
    }
    pkg = out / f"{region['id']}-{version}.rota"
    pack(files, manifest, pkg)
    entry = {k: manifest[k] for k in ("id", "version", "country", "countryName", "name", "coverage", "dataDate", "format")}
    entry |= {
        "mapSchema": SCHEMA, "routingTiles": engine, "resources": RESOURCES,
        "url": a.url or f"https://ORNEK-ADRESI-DEGISTIRIN.invalid/{pkg.name}",
        "size": pkg.stat().st_size, "installedSize": sum(f["size"] for f in manifest["files"].values()),
        "sha256": sha256(pkg),
    }
    cat = out / f"{region['id']}-{version}.katalog.json"
    cat.write_text(json.dumps(entry, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"HAZIR: {pkg}  ({pkg.stat().st_size / 1e6:.1f} MB, kurulu {entry['installedSize'] / 1e6:.1f} MB)")
    log(f"Katalog girdisi: {cat}")


if __name__ == "__main__":
    main()
