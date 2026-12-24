"""OpenStreetMap'in resmî dünya dosyasından bölge kaynaklarını (.osm.pbf) keser. Geofabrik'e istek göndermez.

Dünya dosyası (~96 GB) diske inmez, akış hâlinde okunur. Bölüm önce tek parça kesilir, eyalet ve ülkeler ondan
ayrılır; --ek ile verilen bölgeler doğrudan dünya dosyasından kesilir. Sınırlar bolgeler.json dosyasındadır.

  python kaynak_kes.py --bolum abd --ek albania,denmark --cikti kesit --gozler 12
Çıktı: <cikti>/<göz>/<bölge>-latest.osm.pbf ve <cikti>/liste.json (üretim işlerinin bölge ve göz listesi)
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import sirali_uret as sira

PLANET = "https://planet.openstreetmap.org/pbf/planet-latest.osm.pbf"
PARENT = {"abd": "us", "asya": "asia", "amerika": "_amerika", "afrika": "_afrika", "okyanusya": "_okyanusya"}
# osmium "smart" kesimde bölge başına 2-4 GB bellek ister; üretim makinesinde 16 GB var
AT_ONCE = 4


def osmium(*cmd, **kw) -> subprocess.CompletedProcess:
    return subprocess.run(["osmium", *map(str, cmd)], check=True, **kw)


def cut(src, regions: dict[str, dict], out: Path, stamp: str) -> None:
    """Bölgeleri sınırı aşan yol ve çokgenler bütün kalacak biçimde keser."""
    out.mkdir(parents=True, exist_ok=True)
    ids = list(regions)
    for i in range(0, len(ids), AT_ONCE):
        part = ids[i:i + AT_ONCE]
        sira.log(f"kesiliyor: {', '.join(part)}")
        conf = out / "kesim.json"
        conf.write_text(json.dumps({"directory": str(out), "extracts": [
            {"output": f"{w.replace('/', '-')}-latest.osm.pbf", "multipolygon": regions[w]["coordinates"]} for w in part]}))
        osmium("extract", "--strategy=smart", "--set-bounds", "--overwrite", "--no-progress",
               f"--output-header=osmosis_replication_timestamp={stamp}", "-c", conf, src)
        conf.unlink()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--bolum", choices=[*PARENT, ""], default="")
    p.add_argument("--ek", default="", help="virgülle ayrılmış bölgeler")
    p.add_argument("--cikti", type=Path, required=True)
    p.add_argument("--gozler", type=int, default=12)
    p.add_argument("--dunya", default=PLANET)
    a = p.parse_args()

    props = {f["properties"]["id"]: f for f in json.loads(sira.REGIONS.read_text(encoding="utf-8"))["features"]}
    shape = {k: f["geometry"] for k, f in props.items()}
    index = {k: f["properties"] for k, f in props.items()}
    inner = [w.lstrip("!") for w in sira.sections(index)[a.bolum]] if a.bolum else []
    extra = [w for w in a.ek.replace(" ", "").split(",") if w]
    if bad := [w for w in extra if w not in shape]:
        sys.exit(f"bolgeler.json içinde olmayan bölge: {bad}")
    inner = [w for w in inner if not sira.published(w)]
    a.cikti = a.cikti.resolve()
    a.cikti.mkdir(parents=True, exist_ok=True)
    if not inner and not extra:
        (a.cikti / "liste.json").write_text("[]")
        return sira.log("Üretilecek bölge kalmadı")

    src = a.dunya
    if src.startswith("http"):
        with urllib.request.urlopen(urllib.request.Request(src, method="HEAD", headers=sira.AGENT), timeout=60) as r:
            src = r.url     # yönlendirmenin sonu: tarihli dosya; bütün okumalar aynı dosyadan olur
        tool = a.cikti / "arac"
        tool.mkdir(exist_ok=True)
        (tool / "curl").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{sira.HERE / "akis.py"}" "$@"\n')
        (tool / "curl").chmod(0o755)
        # osmium ilerleme çubuğu için dosya boyutunu diskte arar: adresle aynı adda boş bir yer tutucu yeter
        os.chdir(tool)
        Path(src).parent.mkdir(parents=True, exist_ok=True)
        Path(src).touch()
        os.environ["PATH"] = f"{tool}{os.pathsep}{os.environ['PATH']}"
    stamp = osmium("fileinfo", "-g", "header.option.osmosis_replication_timestamp", src, capture_output=True, text=True).stdout.strip()
    try:
        time.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        sys.exit(f"Dünya dosyasının tarihi okunamadı: {stamp!r}")
    sira.log(f"kaynak {src} ({stamp})")

    done = a.cikti / "tumu"
    first = {w: shape[w] for w in extra} | ({PARENT[a.bolum]: shape[PARENT[a.bolum]]} if inner else {})
    cut(src, first, done, stamp)
    if inner:
        big = done / f"{PARENT[a.bolum]}-latest.osm.pbf"
        sira.log(f"ara dosya {big.stat().st_size / 1e9:.1f} GB")
        cut(big, {w: shape[w] for w in inner}, done, stamp)
        big.unlink()

    # Üretim işleri yalnızca kendi gözünü indirir: boyutlar gözlere dengeli dağıtılır
    load, rows = [0] * a.gozler, []
    for w in sorted(extra + inner, key=lambda w: -(done / f"{w.replace('/', '-')}-latest.osm.pbf").stat().st_size):
        f = done / f"{w.replace('/', '-')}-latest.osm.pbf"
        n = f.stat().st_size
        if n < 5000:
            # Bir bölge yüzünden saatler süren kesim boşa gitmesin: o bölge atlanır, iş sayfasında hata olarak görünür
            print(f"::error::{w} boş kesildi ({n} bayt), atlandı", flush=True)
            f.unlink()
            continue
        g = load.index(min(load))
        load[g] += n
        (a.cikti / str(g)).mkdir(exist_ok=True)
        f.rename(a.cikti / str(g) / f.name)
        rows.append({"region": w, "slot": g, "size": n, "source": src if src.startswith("http") else PLANET})
        sira.log(f"{w}: {n / 1e6:.0f} MB, göz {g}")
    (a.cikti / "liste.json").write_text(json.dumps(rows))


if __name__ == "__main__":
    main()
