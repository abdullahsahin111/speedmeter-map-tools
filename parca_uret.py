"""Bir ülkeyi (ya da ülke grubunu) 1°×1° küçük harita parçalarına böler.

Girdi : lisanslı .osm.pbf + grup tanımı (gruplar/*.json) + dünya deniz çokgenleri (osmdata.openstreetmap.de)
Çıktı : <cikti>/<grup>/<sürüm>/base.map      ortak dosya: uzak harita (z0-7) + ana yollar + yerleşim adları + lisans
        <cikti>/<grup>/<sürüm>/n41e028.map   parça: harita (z8-14) + yol karoları + sokak ve yer adları
        <cikti>/<grup>/<sürüm>/pieces.json   parça listesi
        <cikti>/<grup>/<sürüm>/group.json    katalog girdisi (katalog.py bunu okur)

Bütün parçalar TEK yol ağı üretiminden kesilir; bu yüzden aynı grubun parçaları telefonda birleşir.
Ayrı üretilen gruplar birbirine bağlanmaz: aralarında rota isteniyorsa aynı gruba konmalıdır.
Yarım kalan üretim aynı komutla kaldığı adımdan sürer. Ayrıntı: README.md
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import unicodedata
import zipfile
from collections import defaultdict
from pathlib import Path

import adlar
import paket_hazirla as ortak

FORMAT = 2
SCHEMA = 1
RESOURCES = 1
BASE_MAX = 7        # bu yakınlığa kadar harita ortak dosyadadır
MAXZOOM = 14
LEVEL_DEG = {0: 4.0, 1: 1.0, 2: 0.25}
STAMP = (1980, 1, 1, 0, 0, 0)
log = ortak.log


# ------------------------------------------------------------------ PMTiles

def varints(b: bytes):
    v = s = 0
    for x in b:
        v |= (x & 127) << s
        if x & 128:
            s += 7
        else:
            yield v
            v = s = 0


def directory(b: bytes) -> list[tuple[int, int, int, int]]:
    it = varints(gzip.decompress(b))
    n = next(it)
    ids, last = [], 0
    for _ in range(n):
        last += next(it)
        ids.append(last)
    runs = [next(it) for _ in range(n)]
    lens = [next(it) for _ in range(n)]
    offs: list[int] = []
    for i in range(n):
        v = next(it)
        offs.append(offs[-1] + lens[i - 1] if v == 0 else v - 1)
    return list(zip(ids, runs, lens, offs))


def entries(f) -> tuple[list[tuple[int, int, int]], int]:
    """(karo no, uzunluk, konum) listesi ve veri bölümünün başı."""
    f.seek(0)
    h = f.read(127)
    if h[:7] != b"PMTiles" or h[7] != 3 or h[97] != 2:
        sys.exit("HATA: beklenen PMTiles v3 (gzip) değil")
    root, rlen, _, _, leaf, _, data, _ = struct.unpack_from("<8Q", h, 8)
    out: list[tuple[int, int, int]] = []

    def walk(off: int, ln: int) -> None:
        f.seek(off)
        for i, run, l, o in directory(f.read(ln)):
            if run == 0:
                walk(leaf + o, l)
            else:
                out.extend((i + k, l, o) for k in range(run))
    walk(root, rlen)
    return out, data


def put_varint(out: bytearray, v: int) -> None:
    while v > 127:
        out.append(v & 127 | 128)
        v >>= 7
    out.append(v)


def pack_dir(rows: list[tuple[int, int, int, int]]) -> bytes:
    o = bytearray()
    put_varint(o, len(rows))
    last = 0
    for r in rows:
        put_varint(o, r[0] - last)
        last = r[0]
    for r in rows:
        put_varint(o, r[1])
    for r in rows:
        put_varint(o, r[2])
    for i, r in enumerate(rows):
        put_varint(o, 0 if i and r[3] == rows[i - 1][3] + rows[i - 1][2] else r[3] + 1)
    return gzip.compress(bytes(o), mtime=0)


def write_pmtiles(dst: Path, src, data: int, rows: list[tuple[int, int, int]], head: bytes, maxzoom: int) -> None:
    """Seçilen karolarla küçük bir PMTiles yazar."""
    blob, at, table = bytearray(), {}, []
    for i, l, o in rows:
        if o not in at:
            at[o] = len(blob)
            src.seek(data + o)
            blob += src.read(l)
        table.append((i, 1, l, at[o]))
    step = 2048
    leaves, root = b"", []
    if len(table) > step:
        for k in range(0, len(table), step):
            d = pack_dir(table[k:k + step])
            root.append((table[k][0], 0, len(d), len(leaves)))
            leaves += d
    else:
        root = table
    rd, meta = pack_dir(root), gzip.compress(b"{}", mtime=0)
    h = bytearray(head)
    p = 127
    struct.pack_into("<8Q", h, 8, p, len(rd), p + len(rd), len(meta), p + len(rd) + len(meta), len(leaves),
                     p + len(rd) + len(meta) + len(leaves), len(blob))
    struct.pack_into("<3Q", h, 72, len(table), len(table), len(at))
    h[96] = 0
    h[101] = maxzoom
    h[118] = min(h[118], maxzoom)
    dst.write_bytes(bytes(h) + rd + meta + leaves + bytes(blob))


def zoom_of(i: int) -> int:
    return (((3 * i + 1).bit_length() - 1) // 2)


def xy_of(i: int, z: int) -> tuple[int, int]:
    t = i - ((1 << 2 * z) - 1) // 3
    x = y = 0
    s = 1
    while s < 1 << z:
        rx = 1 & (t // 2)
        ry = 1 & (t ^ rx)
        if ry == 0:
            if rx:
                x, y = s - 1 - x, s - 1 - y
            x, y = y, x
        x += s * rx
        y += s * ry
        t //= 4
        s <<= 1
    return x, y


def tile_cells(z: int, x: int, y: int) -> tuple[range, range]:
    n = 1 << z
    lat = lambda v: math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * v / n))))
    e = 1e-9
    return (range(math.floor(x / n * 360 - 180 + e), math.floor((x + 1) / n * 360 - 180 - e) + 1),
            range(math.floor(lat(y + 1) + e), math.floor(lat(y) - e) + 1))


# ------------------------------------------------------------------ adımlar

def cell_name(c: tuple[int, int]) -> str:
    x, y = c
    return f"{'s' if y < 0 else 'n'}{abs(y):02d}{'w' if x < 0 else 'e'}{abs(x):03d}"


def schema(work: Path) -> Path:
    """Ortak şema; deniz, kesitten değil hazır dünya çokgenlerinden gelir."""
    s = (ortak.HERE / "harita-semasi.yml").read_text(encoding="utf-8")
    a, b = "    type: geojson\n", "        min_zoom: 0\n        include_when:\n          kind: sea\n"
    if a not in s or b not in s:
        sys.exit("HATA: harita-semasi.yml beklenen biçimde değil")
    out = work / "sema.yml"
    out.write_text(s.replace(a, "    type: shapefile\n").replace(b, "        min_zoom: 0\n"), encoding="utf-8")
    return out


# Bölge dosyası sınırın ötesinden de yerleşim taşır. Bu ülkelerde kare, kendi yazısındaki yerleşimle anılır.
SCRIPT = {"TR": "LATIN"}


def places(pbf: Path, country: str = "") -> dict[tuple[int, int], str]:
    """Her hücrenin en büyük yerleşimi (haritadaki etiket)."""
    import osmium

    want = SCRIPT.get(country, "")
    rank = {"city": 4, "town": 3, "village": 2} | ({"hamlet": 1} if want else {})
    best: dict[tuple[int, int], tuple[int, int, int, str]] = {}
    for o in osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(osmium.filter.KeyFilter("place")):
        r, name = rank.get(o.tags.get("place")), o.tags.get("name")
        if not r or not name:
            continue
        pop = "".join(ch for ch in o.tags.get("population", "") if ch.isdigit())
        own = 2 if all(unicodedata.name(ch, "?").startswith(want) for ch in name if ch.isalpha()) else 0
        local = o.tags.get("name:" + country.lower()) if want else None
        if not own and local:
            own, name = 1, local
        v = (own, r, int(pop[:9] or 0), name[:60])
        c = (math.floor(o.location.lon), math.floor(o.location.lat))
        if c not in best or v[:3] > best[c][:3]:
            best[c] = v
    return {k: v[3] for k, v in best.items()}


def build_roads(pbf: Path, work: Path, jobs: int) -> Path:
    import valhalla
    from valhalla.config import get_config

    tiles = work / "yol"
    done = work / "yol-hazir"
    if done.exists():
        return tiles
    shutil.rmtree(tiles, ignore_errors=True)
    tiles.mkdir(parents=True)
    tool = lambda n: str(Path(valhalla.__file__).parent / "bin" / (n + (".exe" if os.name == "nt" else "")))
    cfg = get_config(tile_extract="", tile_dir=str(tiles), verbose=True)
    cfg["mjolnir"].update(admin=str(work / "admin.sqlite"), timezone="", concurrency=jobs)
    cfg["mjolnir"]["data_processing"]["use_admin_db"] = True
    f = work / "valhalla.json"
    f.write_text(json.dumps(cfg), encoding="utf-8")
    ortak.run([tool("valhalla_build_admins"), "-c", str(f), str(pbf)], work / "valhalla-admin.log")
    ortak.run([tool("valhalla_build_tiles"), "-c", str(f), str(pbf)], work / "valhalla.log")
    for extra in tiles.glob("*.bin"):
        extra.unlink()
    done.write_text("1")
    return tiles


def route(tiles: Path, pts: list[list[float]]) -> tuple[float, float]:
    import valhalla
    from valhalla.config import get_config

    a = valhalla.Actor(get_config(tile_extract="", tile_dir=str(tiles), verbose=False))
    q = {"locations": [{"lon": x, "lat": y, "search_cutoff": 5000} for x, y in pts], "costing": "auto", "units": "kilometers"}
    r = a.route(q)["trip"]["summary"]
    return round(r["length"], 2), round(r["time"] / 60, 1)


class Pack:
    """Aynı girdiden aynı baytları üreten zip."""
    def __init__(self, path: Path):
        self.path, self.raw = path, 0
        self.z = zipfile.ZipFile(path, "w")

    def add(self, name: str, data: bytes, deflate: bool = True) -> None:
        i = zipfile.ZipInfo(name, STAMP)
        i.compress_type = zipfile.ZIP_DEFLATED if deflate else zipfile.ZIP_STORED
        self.z.writestr(i, data)
        self.raw += len(data)

    def close(self) -> tuple[int, int, str]:
        self.z.close()
        return self.path.stat().st_size, self.raw, ortak.sha256(self.path)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--pbf", type=Path, required=True)
    p.add_argument("--grup", type=Path, required=True, help="gruplar/*.json")
    p.add_argument("--deniz", type=Path, required=True, help="water-polygons-split-4326.zip")
    p.add_argument("--cikti", type=Path, required=True, help="depo dışında bir klasör")
    p.add_argument("--planetiler", type=Path, required=True)
    p.add_argument("--java", default="java")
    p.add_argument("--kaynak", default="", help="kesitin alındığı adres (lisans notu)")
    p.add_argument("--ram", default="3g")
    p.add_argument("--is", dest="jobs", type=int, default=3, help="aynı anda çalışan iş sayısı (bilgisayarı zorlamamak için düşük)")
    p.add_argument("--ara-sil", action="store_true", help="bitince ara dosyaları sil")
    a = p.parse_args()

    if os.name == "nt":     # alt işlemler de devralır: bilgisayar kullanılırken üretim geri planda kalır
        import ctypes
        ctypes.windll.kernel32.SetPriorityClass(ctypes.c_void_p(-1), 0x4000)
    else:
        os.nice(10)

    import osmium
    g = json.loads(a.grup.read_text(encoding="utf-8"))
    head = osmium.io.Reader(str(a.pbf)).header()
    date = (head.get("osmosis_replication_timestamp") or dt.date.today().isoformat())[:10]
    version = date.replace("-", "")
    work = a.cikti / "ara" / g["id"]
    out = a.cikti / "yayin" / g["id"] / version
    work.mkdir(parents=True, exist_ok=True)
    if ortak.sha256(a.planetiler) not in ortak.PLANETILER_SHA256.values():
        sys.exit("HATA: planetiler.jar bilinen bir sürüm değil")

    box = head.box()
    bbox = g.get("bbox") or [box.bottom_left.lon, box.bottom_left.lat, box.top_right.lon, box.top_right.lat]
    log(f"1/4 harita  {bbox}")
    pm, done = work / "map.pmtiles", work / "harita-hazir"
    if not done.exists():
        ortak.run([
            a.java, f"-Xmx{a.ram}", "-jar", str(a.planetiler), "generate-custom", f"--schema={schema(work)}",
            f"--osm_path={a.pbf}", f"--sea_path={a.deniz}", f"--output={pm}", f"--tmpdir={work / 'planetiler'}",
            "--bounds=" + ",".join(f"{v:.6f}" for v in bbox), f"--maxzoom={MAXZOOM}", f"--threads={a.jobs}",
            "--nodemap-type=sparsearray", "--storage=mmap", "--force", "--download=false",
        ], work / "planetiler.log")
        shutil.rmtree(work / "planetiler", ignore_errors=True)
        done.write_text("1")

    log("2/4 yol ağı")
    tiles = build_roads(a.pbf, work, a.jobs)
    if g.get("test"):
        log("    örnek rota: %s km, %s dk" % route(tiles, g["test"]))

    log("3/4 parçalar")
    road: dict[tuple[int, int], list[Path]] = defaultdict(list)
    trunk: list[Path] = []
    engine = ""
    for f in sorted(tiles.rglob("*.gph")):
        rel = f.relative_to(tiles).with_suffix("")
        lv, i = int(rel.parts[0]), int("".join(rel.parts[1:]))
        n, d = round(360 / LEVEL_DEG[lv]), LEVEL_DEG[lv]
        if not engine:
            with f.open("rb") as h:
                engine = h.read(32)[16:].split(b"\0")[0].decode("ascii")
        if lv == 0:
            trunk.append(f)
        else:
            road[(math.floor((i % n) * d - 180), math.floor((i // n) * d - 90))].append(f)

    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)
    names = places(a.pbf, g.get("country", ""))
    listing, search, grid = adlar.build(a.pbf)
    with pm.open("rb") as src:
        rows, data = entries(src)
        src.seek(0)
        header = src.read(127)
        low, by_cell = [], defaultdict(list)
        for r in rows:
            z = zoom_of(r[0])
            if z <= BASE_MAX:
                low.append(r)
                continue
            xs, ys = tile_cells(z, *xy_of(r[0], z))
            for cx in xs:
                for cy in ys:
                    if (cx, cy) in road:
                        by_cell[(cx, cy)].append(r)
        # Sınırdan taşan birkaç yol düğümü yüzünden doğan, haritada hiçbir şey göstermeyen kareler sunulmaz
        for c in [c for c in road if not any(zoom_of(r[0]) == MAXZOOM for r in by_cell[c])]:
            del road[c]

        write_pmtiles(work / "base.pmtiles", src, data, low, header, BASE_MAX)
        b = Pack(out / "base.map")
        b.add("base.pmtiles", (work / "base.pmtiles").read_bytes(), deflate=False)
        b.add("LICENSES.txt", ortak.LICENSES.format(source=a.kaynak or a.pbf.name, sha=ortak.sha256(a.pbf), date=date).encode())
        b.add("places.tsv", listing)
        b.add("roads.grid", grid)
        for f in trunk:
            b.add(f.relative_to(tiles).as_posix(), f.read_bytes())
        base = b.close()

        pieces = []
        for c in sorted(road):
            idx, blob, at = bytearray(), bytearray(), {}
            for i, l, o in by_cell[c]:
                if o not in at:
                    at[o] = len(blob)
                    src.seek(data + o)
                    blob += src.read(l)
                idx += struct.pack(">QII", i, at[o], l)
            k = Pack(out / f"{cell_name(c)}.map")
            k.add("tiles.idx", bytes(idx))
            k.add("tiles.bin", bytes(blob), deflate=False)
            k.add("names.tsv", search.get(c, b""))
            for f in road[c]:
                k.add(f.relative_to(tiles).as_posix(), f.read_bytes())
            pieces.append([cell_name(c), *k.close(), names.get(c, "")])

    log("4/4 liste")
    index = json.dumps({"format": FORMAT, "pieces": pieces}, ensure_ascii=False, separators=(",", ":")).encode()
    (out / "pieces.json").write_bytes(index)
    xs = [c[0] for c in road]
    ys = [c[1] for c in road]
    (out / "group.json").write_text(json.dumps({
        "id": g["id"], "version": version, "country": g.get("country", ""), "names": g["names"], "dataDate": date,
        "bounds": [min(xs), min(ys), max(xs) + 1, max(ys) + 1],
        "mapSchema": SCHEMA, "resources": RESOURCES, "routingTiles": engine,
        "base": dict(zip(("size", "installed", "sha256"), base)),
        "pieces": {"count": len(pieces), "size": len(index), "sha256": hashlib.sha256(index).hexdigest()},
    }, ensure_ascii=False, indent=1), encoding="utf-8")
    total = base[0] + sum(q[1] for q in pieces)
    log(f"HAZIR: {len(pieces)} parça, toplam {total / 1e6:.0f} MB, en büyük {max(q[1] for q in pieces) / 1e6:.1f} MB, ortak {base[0] / 1e6:.1f} MB")
    if a.ara_sil:
        shutil.rmtree(work)


if __name__ == "__main__":
    main()
