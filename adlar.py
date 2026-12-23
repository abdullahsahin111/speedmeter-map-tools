"""Arama listesi ve ana yol haritası (parca_uret.py kullanır).

names.tsv  : parçadaki sokaklar ve yerler      places.tsv : gruptaki bütün yerleşimler
Satır      : aranan biçim|bağlamın aranan biçimi <tab> ad <tab> tür <tab> enlem <tab> boylam <tab> bağlam
Tür        : c şehir, t ilçe/kasaba, d semt, v köy, s sokak, p yer
roads.grid : 0,02 derecelik kareler; içinden geçen en büyük yol sınıfı (0 yok … 4 otoyol). Uygulama, inmemiş
             yerlerden geçecek rotanın hangi parçalara değdiğini bununla bulur.
"""
from __future__ import annotations

import math
import struct
import unicodedata
from array import array
from collections import defaultdict
from pathlib import Path

STEP = 0.02
PLACES = {"city": "c", "town": "t", "suburb": "d", "borough": "d", "quarter": "d", "neighbourhood": "d", "village": "v", "hamlet": "v"}
CLASSES = {"motorway": 4, "trunk": 3, "primary": 2, "secondary": 1}
POI = ("amenity", "shop", "tourism", "leisure", "historic", "healthcare", "aeroway", "railway", "office", "craft")
# Adı olsa da aranmayacak küçük nesneler
SKIP = {"bench", "waste_basket", "vending_machine", "parking_space", "bicycle_parking", "recycling", "platform", "rail", "subway",
        "tram", "light_rail", "taxiway", "runway", "parking_position", "gate", "switch", "signal", "stop", "subway_entrance"}
LETTERS = str.maketrans({"ı": "i", "ß": "ss", "ø": "o", "ł": "l", "đ": "d", "æ": "ae", "œ": "oe", "ð": "d", "þ": "th"})


def fold(s: str) -> str:
    """Uygulamadaki PlaceSearch.fold ile AYNI sonucu vermelidir (birim testi bunu denetler)."""
    s = unicodedata.normalize("NFKD", s.lower())
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn").translate(LETTERS)
    return " ".join("".join(ch if ch.isalnum() else " " for ch in s).split())


def clean(s: str) -> str:
    return " ".join(s.split())[:80]


class Near:
    """Noktaya en yakın yerleşim."""
    SIZE = 0.05

    def __init__(self, items: list[tuple[float, float, str]]):
        self.grid = defaultdict(list)
        for i in items:
            self.grid[(int(i[0] // self.SIZE), int(i[1] // self.SIZE))].append(i)

    def find(self, lat: float, lon: float, rings: int) -> str:
        y, x, k = int(lat // self.SIZE), int(lon // self.SIZE), math.cos(math.radians(lat))
        best, name = 1e9, ""
        for r in range(rings + 1):
            if r > 1 and best < ((r - 1) * self.SIZE * k) ** 2:
                break
            for dy in range(-r, r + 1):
                for dx in range(-r, r + 1) if abs(dy) == r else (-r, r):
                    for la, lo, n in self.grid.get((y + dy, x + dx), ()):
                        d = (la - lat) ** 2 + ((lo - lon) * k) ** 2
                        if d < best:
                            best, name = d, n
        return name


def build(pbf: Path) -> tuple[bytes, dict[tuple[int, int], bytes], bytes]:
    """(places.tsv, hücre başına names.tsv, roads.grid)"""
    import numpy as np
    import osmium

    F = osmium.filter
    places: list[tuple[str, str, float, float]] = []
    items: list[tuple[str, str, float, float]] = []

    def poi(tags) -> bool:
        return any(tags.get(k) and tags.get(k) not in SKIP for k in POI)

    for o in osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(F.KeyFilter("name")):
        t = o.tags
        n = clean(t["name"])
        kind = PLACES.get(t.get("place", ""))
        if n and kind:
            places.append((n, kind, o.location.lat, o.location.lon))
        elif n and poi(t):
            items.append((n, "p", o.location.lat, o.location.lon))

    # Yollar: adı olanların orta düğümü, ana yolların bütün düğümleri
    named: list[tuple[str, str, int]] = []
    refs, starts, kinds = array("q"), array("q"), bytearray()
    for o in osmium.FileProcessor(str(pbf), osmium.osm.WAY).with_filter(F.KeyFilter("highway", "name")):
        t, hw = o.tags, o.tags.get("highway", "")
        if not len(o.nodes):
            continue
        n = clean(t.get("name", ""))
        if n and (hw or poi(t)):
            named.append((n, "s" if hw else "p", o.nodes[len(o.nodes) // 2].ref))
        c = CLASSES.get(hw.removesuffix("_link"))
        if c:
            starts.append(len(refs))
            kinds.append(c)
            refs.extend(m.ref for m in o.nodes)
    starts.append(len(refs))

    want = np.unique(np.concatenate([np.frombuffer(refs, "i8") if refs else np.empty(0, "i8"),
                                     np.fromiter((x[2] for x in named), "i8", len(named))]))
    lat, lon = np.full(len(want), np.nan), np.full(len(want), np.nan)
    ids, la, lo = array("q"), array("d"), array("d")
    for o in osmium.FileProcessor(str(pbf), osmium.osm.NODE).with_filter(F.IdFilter(want.tolist())):
        ids.append(o.id)
        la.append(o.location.lat)
        lo.append(o.location.lon)
    at = np.searchsorted(want, np.frombuffer(ids, "i8"))
    lat[at], lon[at] = np.frombuffer(la), np.frombuffer(lo)

    for (n, k, _), i in zip(named, np.searchsorted(want, np.fromiter((x[2] for x in named), "i8", len(named)))):
        if not np.isnan(lat[i]):
            items.append((n, k, float(lat[i]), float(lon[i])))

    small = Near([(a, b, n) for n, k, a, b in places if k in "dv"])
    big = Near([(a, b, n) for n, k, a, b in places if k in "ct"])

    def line(n: str, k: str, a: float, b: float, ctx: str) -> bytes:
        return f"{fold(n)}|{fold(ctx)}\t{n}\t{k}\t{a:.5f}\t{b:.5f}\t{ctx}\n".encode()

    def context(n: str, *parts: str) -> str:
        out: list[str] = []
        for x in parts:
            if x and x != n and x not in out:
                out.append(x)
        return ", ".join(out)

    order = {k: i for i, k in enumerate("ctdv")}
    top = sorted({(order[k], n, round(a, 5), round(b, 5)) for n, k, a, b in places})
    listing = b"".join(line(n, "ctdv"[o], a, b, context(n, big.find(a, b, 8))) for o, n, a, b in top)

    cells: dict[tuple[int, int], list[bytes]] = defaultdict(list)
    seen = set()
    for n, k, a, b in sorted(items):
        ctx = context(n, small.find(a, b, 1), big.find(a, b, 6))
        c = (math.floor(b), math.floor(a))
        key = (c, n, k, ctx)
        if fold(n) and key not in seen:     # aynı semtteki aynı adlı sokağın bölümleri tek satırdır
            seen.add(key)
            cells[c].append(line(n, k, a, b, ctx))

    # Ana yol haritası: her yolun düğümleri arası sıklaştırılıp karelere işlenir
    r, s = np.frombuffer(refs, "i8"), np.frombuffer(starts, "i8")
    pos = np.searchsorted(want, r)
    grid = struct.pack(">4i", 0, 0, 0, 0)
    if len(r) > 1:
        cls = np.repeat(np.frombuffer(bytes(kinds), "u1"), np.diff(s))
        y, x = lat[pos], lon[pos]
        inside = np.ones(len(r) - 1, bool)
        inside[s[1:-1] - 1] = False
        ok = inside & ~np.isnan(y[:-1] + y[1:])
        y0, y1, x0, x1, c = y[:-1][ok], y[1:][ok], x[:-1][ok], x[1:][ok], cls[:-1][ok]
        parts = np.ceil(np.maximum(abs(y1 - y0), abs(x1 - x0)) / (STEP / 2)).astype(int) + 1
        i = np.repeat(np.arange(len(c)), parts)
        f = (np.arange(len(i)) - np.repeat(np.cumsum(parts) - parts, parts)) / np.repeat(np.maximum(parts - 1, 1), parts)
        gy = np.floor((y0[i] + (y1[i] - y0[i]) * f + 90) / STEP).astype(int)
        gx = np.floor((x0[i] + (x1[i] - x0[i]) * f + 180) / STEP).astype(int)
        w, h, gx0, gy0 = int(np.ptp(gx)) + 1, int(np.ptp(gy)) + 1, int(gx.min()), int(gy.min())
        g = np.zeros((h, w), "u1")
        np.maximum.at(g, (gy - gy0, gx - gx0), c[i])
        grid = struct.pack(">4i", gx0, gy0, w, h) + g.tobytes()
    return listing, {k: b"".join(v) for k, v in cells.items()}, grid
