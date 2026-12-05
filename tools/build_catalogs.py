"""
Sakinat — butun dunyo masjidlari katalogi (OpenStreetMap), GitHub Pages orqali tarqatiladi. GitHub Actions haftada bir
ishga tushiradi (.github/workflows/update-catalogs.yml). Qo'lda (repo ildizidan):

    python tools/build_catalogs.py                    # butun dunyo
    python tools/build_catalogs.py --box 36,60,48,80  # faqat shu to'rtburchak (janub,g'arb,shimol,sharq) — sinov uchun
    python tools/build_catalogs.py --cache osm_cache  # Overpass javoblarini saqlab, qayta yuklamaslik (sinov uchun)

Qanday ishlaydi:
  * Yuklash: dunyo 20°×20° kvadratlarga bo'linadi (kenglik -60..80) va har biri Overpass'dan alohida so'raladi
    (davlat chegarasi bo'yicha so'rov 2026-12-05 da juda sekin edi: har davlatga ~2 daqiqa). Og'ir kvadrat (server
    vaqti tugasa) 4 ga bo'linib qayta so'raladi (10°, 5°, 2.5°). Ikkita oqim, har biri boshqa serverdan boshlaydi.
  * Fayllar: masjidlar doimiy to'r bo'yicha qismlarga bo'linadi — 32° katak, masjid ko'p bo'lsa 16°, 8°, ... 1° gacha;
    bitta faylda ko'pi bilan MAX_PART_ROWS masjid. KEY = w_<lat0>_<lon0>_<o'lcham>. Chegaralar doimiy, shuning uchun
    ma'lumot o'zgarmagan qism fayli (va sha1) o'zgarmaydi — telefon faqat haqiqiy yangilanishni yuklaydi.
  * index.json: {"countries": {KEY: {file, count, sha1, updated, cells}}} — ilova formati o'zgarmagan ("countries"
    nomi tarixiy). cells — kamida bitta masjid bor 1°×1° kataklar; telefon o'z atrofidagi 9 katakka tushgan qismni oladi.
  * Himoya: yuklanmagan kvadrat uchun eski fayllardagi masjidlar saqlanib qoladi; jami masjidlar 20% dan ko'p
    kamaysa — hech narsa yozilmaydi; qism masjidlari 20% dan ko'p kamaysa — o'sha qismning eski fayli qoladi.
  * Vaqt chegarasi (--budget-min): eng uzoq yangilanmagan kvadratlar birinchi; ulgurilmagani keyingi safar.
    O'tgan safar masjid chiqmagan kvadrat (okean, Antarktida yaqini) EMPTY_RECHECK_DAYS kunda bir tekshiriladi.
  * Qoidalar ilova bilan bir xil: amenity=place_of_worship + religion=muslim yoki building=mosque; nom:
    name -> name:uz -> name:ru -> name:en -> "Nomsiz masjid"; xaroba/qurilish/tashlab ketilgan olinmaydi; 60 m ichidagi
    nusxalardan bittasi (nomlisi > bino konturi > nuqta).
"""
import argparse
import concurrent.futures as cf
import datetime as dt
import hashlib
import json
import math
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "catalog" / "v1"
UNNAMED = "Nomsiz masjid"
DEDUP_M = 60.0
MAX_DROP = 0.20
MAX_PART_ROWS = 30_000  # ~2 MB fayl (gzip bilan ~0.6 MB)
TOP_BLOCK = 32
TILE = 20
LAT_MIN, LAT_MAX = -60, 80
MIN_TILE = 2.5
EMPTY_RECHECK_DAYS = 28
OVERPASS = [
    "https://overpass-api.de/api/interpreter",
    # VK Maps instansi: 2026-12-01 da boshqalari band bo'lganda ko'p so'rovga javob bergan
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
]
UA = "Sakinat-catalog-builder/3.0 (github.com/azamat180195/sakinat)"
_print_lock = threading.Lock()


def log(*a):
    with _print_lock:
        print(*a, flush=True)


def fmt(x):
    return f"{x:g}"


def tile_key(s, w):
    return f"{fmt(s)}_{fmt(w)}"


def query(s, w, n, e):
    bb = f"({s},{w},{n},{e})"
    return f"""[out:json][timeout:300];
(
  nwr["amenity"="place_of_worship"]["religion"="muslim"]{bb};
  nwr["building"="mosque"]{bb};
);
out center tags;"""


class Heavy(Exception):
    """So'rov server uchun og'ir (vaqt/xotira tugadi) — kvadratni bo'lish kerak."""


def post(url, q):
    t0 = time.time()
    req = urllib.request.Request(url, data=urllib.parse.urlencode({"data": q}).encode(), headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=360) as r:
            body = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 504 and time.time() - t0 > 100:
            raise Heavy(f"504 {time.time() - t0:.0f}s")
        raise
    except TimeoutError:
        raise Heavy("client timeout")
    root = json.loads(body)
    remark = str(root.get("remark") or "").lower()
    if "timed out" in remark or "out of memory" in remark or "memory" in remark:
        raise Heavy(remark[:120])
    if "error" in remark:
        raise RuntimeError(remark[:160])
    if "elements" not in root:
        raise RuntimeError("javobda elements yo'q")
    return root["elements"]


def excluded(tags):
    if tags.get("historic") == "ruins" or tags.get("ruins") == "yes" or tags.get("building") in ("construction", "ruins"):
        return True
    return any(k.startswith(("disused", "abandoned", "demolished", "razed")) for k in tags)


def items_of(elements):
    out = []
    for el in elements:
        tags = el.get("tags") or {}
        if excluded(tags):
            continue
        if "lat" in el and "lon" in el:
            lat, lon = el["lat"], el["lon"]
        elif "center" in el:
            lat, lon = el["center"]["lat"], el["center"]["lon"]
        else:
            continue
        name = next((tags[k].strip() for k in ("name", "name:uz", "name:ru", "name:en") if (tags.get(k) or "").strip()), None)
        out.append((f"osm_{el['type']}_{el['id']}", name or UNNAMED, name is not None, el["type"] != "node", lat, lon))
    return out


class Fetcher:
    def __init__(self, cache, deadline):
        self.cache = cache
        self.deadline = deadline

    def one(self, s, w, n, e, first):
        """Bitta kvadrat: elementlar; Heavy (bo'lish kerak) yoki None (hamma server band)."""
        key = f"{fmt(s)}_{fmt(w)}_{fmt(n)}_{fmt(e)}"
        if self.cache:
            p = self.cache / f"tile_{key}.json"
            if p.exists():
                return json.loads(p.read_text(encoding="utf-8"))
        q = query(s, w, n, e)
        heavy = 0
        order = OVERPASS[first:] + OVERPASS[:first]
        for attempt in range(3):
            for url in order:
                if time.time() > self.deadline:
                    return None
                t0 = time.time()
                try:
                    els = post(url, q)
                except Heavy as ex:
                    heavy += 1
                    log(f"  {key}: {url.split('/')[2]} og'ir ({ex})")
                    if heavy >= 2:
                        raise
                    continue
                except Exception as ex:
                    log(f"  {key}: {url.split('/')[2]} {type(ex).__name__}: {str(ex)[:90]} ({time.time() - t0:.0f}s)")
                    continue
                log(f"  {key}: {url.split('/')[2]} {len(els)} obyekt, {time.time() - t0:.0f}s")
                if self.cache:
                    (self.cache / f"tile_{key}.json").write_text(json.dumps(els, ensure_ascii=False), encoding="utf-8")
                return els
            if heavy:
                raise Heavy("og'ir")
            time.sleep(30 * (attempt + 1))  # hamma server band — biroz kutamiz
        return None

    def area(self, s, w, n, e, first):
        """(elementlar, yuklanmagan kvadratlar)."""
        try:
            els = self.one(s, w, n, e, first)
            if els is not None:
                return els, []
            return [], [(s, w, n, e)]
        except Heavy:
            hs, hw = (n - s) / 2, (e - w) / 2
            if max(hs, hw) < MIN_TILE:
                return [], [(s, w, n, e)]
            all_els, failed = [], []
            for box in ((s, w, s + hs, w + hw), (s, w + hw, s + hs, e), (s + hs, w, n, w + hw), (s + hs, w + hw, n, e)):
                els, f = self.area(*box, first)
                all_els.extend(els)
                failed.extend(f)
            return all_els, failed


def dist(a, b, c, d):
    r = 6371000.0
    p1, p2 = math.radians(a), math.radians(c)
    dp, dl = p2 - p1, math.radians(d - b)
    return 2 * r * math.asin(math.sqrt(math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2))


def dedup(items):
    # Ustuvorlik: nomlisi > bino konturi > nuqta; tenglikda ID bo'yicha (natija barqaror bo'lsin)
    items.sort(key=lambda i: (not i[2], not i[3], i[0]))
    cell = 0.001
    grid = {}
    kept = []
    seen = set()
    for it in items:
        if it[0] in seen:
            continue
        cx, cy = math.floor(it[4] / cell), math.floor(it[5] / cell)
        if any(
            dist(it[4], it[5], o[4], o[5]) < DEDUP_M
            for dx in (-1, 0, 1) for dy in (-1, 0, 1) for o in grid.get((cx + dx, cy + dy), ())
        ):
            continue
        seen.add(it[0])
        grid.setdefault((cx, cy), []).append(it)
        kept.append(it)
    return kept


def cell_of(row):
    return math.floor(row[2]), math.floor(row[3])


def split_parts(rows):
    """[(key, rows)] — doimiy to'r: 32° katak, ko'p bo'lsa 16°, 8°, ... 1°."""
    parts = []

    def rec(lat0, lon0, size, rs):
        if len(rs) <= MAX_PART_ROWS or size == 1:
            parts.append((f"w_{lat0}_{lon0}_{size}", rs))
            return
        h = size // 2
        groups = {}
        for r in rs:
            la, lo = cell_of(r)
            groups.setdefault((lat0 + (h if la - lat0 >= h else 0), lon0 + (h if lo - lon0 >= h else 0)), []).append(r)
        for k in sorted(groups):
            rec(k[0], k[1], h, groups[k])

    top = {}
    for r in rows:
        la, lo = cell_of(r)
        top.setdefault((la // TOP_BLOCK * TOP_BLOCK, lo // TOP_BLOCK * TOP_BLOCK), []).append(r)
    for k in sorted(top):
        rec(k[0], k[1], TOP_BLOCK, top[k])
    return parts


def body_of(key, rows):
    return json.dumps({"v": 1, "iso": key, "m": rows}, ensure_ascii=False, separators=(",", ":"))


def inside(lat, lon, box):
    s, w, n, e = box
    return s <= lat < n and w <= lon < e


def old_rows_in(old_entries, boxes):
    """Yuklanmagan kvadratlar uchun eski fayllardagi masjidlar (item ko'rinishida)."""
    out = []
    for v in old_entries.values():
        p = OUT / v["file"]
        if not p.exists():
            continue
        cells = [tuple(map(int, c.split("_"))) for c in v.get("cells", [])]
        if cells and not any(any(b[0] - 1 <= la < b[2] and b[1] - 1 <= lo < b[3] for b in boxes) for la, lo in cells):
            continue
        for r in json.loads(p.read_text(encoding="utf-8"))["m"]:
            if any(inside(r[2], r[3], b) for b in boxes):
                out.append((r[0], r[1], r[1] != UNNAMED, not r[0].startswith("osm_node"), r[2], r[3]))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--box", help="janub,g'arb,shimol,sharq — faqat shu hudud (sinov uchun; boshqa joylar eski holicha)")
    ap.add_argument("--cache", help="Overpass javoblarini saqlash papkasi")
    ap.add_argument("--budget-min", type=float, default=280.0, help="yuklashga ajratilgan umumiy vaqt (daqiqa)")
    ap.add_argument("--threads", type=int, default=2)
    a = ap.parse_args()
    cache = Path(a.cache) if a.cache else None
    if cache:
        cache.mkdir(parents=True, exist_ok=True)

    OUT.mkdir(parents=True, exist_ok=True)
    index_path = OUT / "index.json"
    old_index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {}
    old = old_index.get("countries", {})
    old_tiles = old_index.get("tiles", {})
    today = dt.date.today().isoformat()

    def tile_info(t):
        v = old_tiles.get(tile_key(t[0], t[1]))
        if isinstance(v, dict):
            return v.get("d", ""), v.get("n")
        return (v or ""), None  # eski format: faqat sana

    tiles = [(s, w, s + TILE, w + TILE) for s in range(LAT_MIN, LAT_MAX, TILE) for w in range(-180, 180, TILE)]
    if a.box:
        bs, bw, bn, be = map(float, a.box.split(","))
        tiles = [(bs, bw, bn, be)]
    else:
        # Yaqinda bo'sh chiqqan kvadratlar (okean) har safar so'ralmaydi — serverlarga yuk va vaqt tejaladi
        recheck = (dt.date.today() - dt.timedelta(days=EMPTY_RECHECK_DAYS)).isoformat()
        quiet = [t for t in tiles if tile_info(t)[1] == 0 and tile_info(t)[0] > recheck]
        tiles = [t for t in tiles if t not in quiet]
        if quiet:
            log(f"{len(quiet)} ta bo'sh kvadrat bu safar o'tkazib yuborildi (oxirgi tekshiruvdan {EMPTY_RECHECK_DAYS} kun o'tmagan)")
    # Eng uzoq yangilanmaganlar birinchi
    tiles.sort(key=lambda t: (tile_info(t)[0], t))
    fetcher = Fetcher(cache, time.time() + a.budget_min * 60)
    t_begin = time.time()
    elements_n = 0
    items = []
    failed = []
    tiles_done = {}
    lock = threading.Lock()

    def job(i_tile):
        i, t = i_tile
        els, f = fetcher.area(*t, first=i % 2)
        its = items_of(els)
        with lock:
            nonlocal elements_n
            elements_n += len(els)
            items.extend(its)
            failed.extend(f)
            if not f:
                tiles_done[tile_key(t[0], t[1])] = {"d": today, "n": len(its)}
            log(f"[{len(tiles_done)}/{len(tiles)}] {tile_key(t[0], t[1])}: {len(its)} masjid"
                + (f", yuklanmagan {len(f)} bo'lak" if f else "") + f" ({(time.time() - t_begin) / 60:.0f} daq)")

    with cf.ThreadPoolExecutor(max_workers=a.threads) as ex:
        list(ex.map(job, enumerate(tiles)))

    if a.box:
        # Faqat shu hudud yangilandi: tashqaridagi eski masjidlar o'z joyida
        outside = (-90, -180, bs, 180), (bn, -180, 90, 180), (bs, -180, bn, bw), (bs, be, bn, 180)
        failed.extend(b for b in outside if b[0] < b[2] and b[1] < b[3])
    reused = old_rows_in(old, failed) if failed else []
    if reused:
        log(f"Yuklanmagan {len(failed)} bo'lak uchun eski fayllardan {len(reused)} masjid olindi")
    kept = dedup(items + reused)
    kept.sort(key=lambda i: i[0])
    rows = [[i[0], i[1], round(i[4], 6), round(i[5], 6)] for i in kept]
    old_total = sum(v["count"] for v in old.values())
    log(f"Overpass: {elements_n} obyekt -> {len(rows)} masjid (avval {old_total})")
    if old_total and len(rows) < old_total * (1 - MAX_DROP):
        log(f"Jami masjidlar {old_total} -> {len(rows)}: {MAX_DROP:.0%} dan ko'p kamaydi — chala javob, hech narsa yozilmadi")
        sys.exit(1)

    new = {}
    changed = []
    for key, prow in split_parts(rows):
        prev = old.get(key)
        if prev and len(prow) < prev["count"] * (1 - MAX_DROP) and (OUT / prev["file"]).exists():
            log(f"{key}: {prev['count']} -> {len(prow)} — shubhali, eski fayl qoladi")
            new[key] = prev
            continue
        body = body_of(key, prow)
        sha = hashlib.sha1(body.encode("utf-8")).hexdigest()
        if prev and prev.get("sha1") == sha:
            new[key] = prev
            continue
        (OUT / f"{key}.json").write_text(body, encoding="utf-8")
        new[key] = {
            "file": f"{key}.json",
            "count": len(prow),
            "sha1": sha,
            "updated": today,
            "cells": sorted({f"{c[0]}_{c[1]}" for c in map(cell_of, prow)}),
        }
        changed.append(f"{key} {prev['count'] if prev else 0}->{len(prow)}")

    tiles_all = dict(old_tiles)
    tiles_all.update(tiles_done)
    index = {"v": 1, "generated": today, "countries": new, "tiles": dict(sorted(tiles_all.items()))}
    if changed or set(new) != set(old) or tiles_all != old_tiles:
        index_path.write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    referenced = {v["file"] for v in new.values()} | {"index.json"}
    removed = sorted(p.name for p in OUT.glob("*.json") if p.name not in referenced)
    for name in removed:
        (OUT / name).unlink()
    size_mb = sum((OUT / v["file"]).stat().st_size for v in new.values()) / 1e6
    log(f"Jami: {len(new)} fayl ({size_mb:.1f} MB), {sum(v['count'] for v in new.values())} masjid; "
        f"o'zgargan {len(changed)}, o'chirilgan {len(removed)}; vaqt {(time.time() - t_begin) / 60:.0f} daq")
    if failed and not a.box:
        log("Yuklanmagan bo'laklar (eski holicha, keyingi safar birinchi):", ", ".join(tile_key(f[0], f[1]) + f"/{fmt(f[2] - f[0])}" for f in failed))


if __name__ == "__main__":
    main()
