"""kaynak_kes.py denemesi: küçük bir yapay dünya dosyasını yerel sunucudan akıtır, keser ve sonucu denetler."""
import functools
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

import osmium

work = Path("deneme").resolve()
shutil.rmtree(work, ignore_errors=True)
work.mkdir()
planet = work / "planet.osm.pbf"
h = osmium.io.Header()
h.set("osmosis_replication_timestamp", "2026-12-14T00:00:00Z")
places = {1: (19.8, 41.3), 2: (22.5, 41.3), 3: (10.0, 56.0), 4: (-86.8, 33.5), 5: (-112.0, 33.4), 6: (-140.0, 0.0), 7: (-66.5, 18.2)}
with osmium.SimpleWriter(str(planet), header=h) as w:
    for i, at in places.items():
        w.add_node(osmium.osm.mutable.Node(id=i, location=at, version=1, tags={"place": "town", "name": str(i)}))
    n = 100
    for x, y in ((19.8, 41.3), (10.0, 56.0), (-86.8, 33.5), (-112.0, 33.4), (-66.5, 18.2)):     # boş dosya sayılmasın diye dolgu
        for k in range(3000):
            w.add_node(osmium.osm.mutable.Node(id=n, location=(x + k * 7919 % 997 / 9000, y + k * 104729 % 991 / 9000), version=1, tags={"name": f"{k * 2654435761 % 2**32:x}"}))
            n += 1
    w.add_way(osmium.osm.mutable.Way(id=1, version=1, nodes=[1, 2], tags={"highway": "primary"}))       # Arnavutluk sınırını aşar


class Server(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass

    def end_headers(self):
        self.send_header("ETag", '"1"')
        super().end_headers()


srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Server, directory=str(work)))
threading.Thread(target=srv.serve_forever, daemon=True).start()
out = work / "cut"
subprocess.run([sys.executable, "-c", "import sys, sirali_uret as s, kaynak_kes as k\n"
                "s.published = lambda w: w not in ('us/alabama', 'us/arizona', 'us/puerto-rico', 'us/us-virgin-islands')\nk.main()",
                "--bolum", "abd", "--ek", "albania,denmark", "--cikti", str(out), "--gozler", "3",
                "--dunya", f"http://127.0.0.1:{srv.server_port}/planet.osm.pbf"], check=True, env=os.environ | {"PYTHONPATH": str(Path(__file__).parent)})
rows = {r["region"]: r for r in json.loads((out / "liste.json").read_text())}
want = {"albania": {1, 2}, "denmark": {3}, "us/alabama": {4}, "us/arizona": {5}, "us/puerto-rico": {7}}     # Virgin Adaları boş: atlanmalı
assert rows.keys() == want.keys(), rows
for rid, ids in want.items():
    f = out / str(rows[rid]["slot"]) / f"{rid.replace('/', '-')}-latest.osm.pbf"
    head = osmium.io.Reader(str(f)).header()
    assert head.get("osmosis_replication_timestamp") == "2026-12-14T00:00:00Z", head.get("osmosis_replication_timestamp")
    assert head.box().valid(), f"{rid}: sınır kutusu yok"
    got = {o.id for o in osmium.FileProcessor(str(f), osmium.osm.NODE) if o.id < 100}
    assert got == ids, (rid, got)
shutil.rmtree(work)
print("kesim denemesi geçti")
