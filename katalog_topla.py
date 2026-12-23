"""R2'ye yüklenmiş grupların group.json dosyalarını herkese açık adresten indirir; katalog bunlardan imzalanır.

Yalnızca okur. Her grubun son günlerdeki en yeni sürümünü arar; aynı gruptan tek sürüm bırakır.

  python katalog_topla.py --yayin D:/rota-uretim/katalog --grup turkey --grup andorra [--gun 10]
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import urllib.error
import urllib.request
from pathlib import Path

BASE = "https://map.iyicode.com/v2"


def fetch(url: str) -> bytes | None:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "map-tools"}), timeout=30) as r:
            return r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--yayin", type=Path, required=True)
    p.add_argument("--grup", action="append", required=True)
    p.add_argument("--gun", type=int, default=5)
    a = p.parse_args()
    today = dt.datetime.now(dt.timezone.utc).date()
    missing = []
    for group in a.grup:
        for back in range(a.gun):
            version = (today - dt.timedelta(days=back)).strftime("%Y%m%d")
            data = fetch(f"{BASE}/{group}/{version}/group.json")
            if data is None:
                continue
            info = json.loads(data)
            if (info["id"], info["version"]) != (group, version):
                raise SystemExit(f"Beklenmeyen içerik: {group}/{version}")
            shutil.rmtree(a.yayin / group, ignore_errors=True)
            out = a.yayin / group / version
            out.mkdir(parents=True)
            (out / "group.json").write_bytes(data)
            print(f"{group} {version}")
            break
        else:
            missing.append(group)
    if missing:
        print("R2'de bulunamadı:", ", ".join(missing))


if __name__ == "__main__":
    main()
