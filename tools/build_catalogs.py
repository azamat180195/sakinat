"""
Sakinat — davlatlar bo'yicha masjidlar katalogini OpenStreetMap'dan yangilaydi (GitHub Actions haftada bir ishga
tushiradi: .github/workflows/update-catalogs.yml). Qo'lda: `python tools/build_catalogs.py` (repo ildizidan).

  * Davlatlar ro'yxati: catalog/countries.txt (har qatorda ISO kod, # — izoh).
  * Natija: catalog/v1/<ISO>.json va catalog/v1/index.json (ilova shularni o'qiydi).
  * Himoya: server javob bermasa yoki masjidlar soni avvalgisidan 20% dan ko'p kamaysa (chala javob) — o'sha davlatning
    eski fayli o'zgarmaydi. Davlat fayli faqat ma'lumot o'zgarganda o'zgaradi (sana yozilmaydi), shuning uchun
    telefonlar faqat haqiqiy yangilanishni yuklaydi.
  * Qoidalar ilova bilan bir xil: amenity=place_of_worship + religion=muslim yoki building=mosque; nom:
    name -> name:uz -> name:ru -> name:en -> "Nomsiz masjid"; xaroba/qurilish/tashlab ketilgan olinmaydi; 60 m ichidagi
    nusxalardan bittasi (nomlisi > bino konturi > nuqta).
"""
import datetime as dt
import hashlib
import json
import math
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "catalog" / "v1"
COUNTRIES = ROOT / "catalog" / "countries.txt"
UNNAMED = "Nomsiz masjid"
DEDUP_M = 60.0
MAX_DROP = 0.20
OVERPASS = [
    "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    "https://overpass-api.de/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]


def query(iso):
    return f"""[out:json][timeout:900];
area["ISO3166-1"="{iso}"][admin_level=2]->.c;
(
  nwr(area.c)["amenity"="place_of_worship"]["religion"="muslim"];
  nwr(area.c)["building"="mosque"];
);
out center tags;"""


def download(iso, attempts=3):
    data = urllib.parse.urlencode({"data": query(iso)}).encode()
    for attempt in range(attempts):
        for url in OVERPASS:
            t0 = time.time()
            try:
                req = urllib.request.Request(url, data=data, headers={"User-Agent": "Sakinat-catalog-builder/1.0 (github.com/azamat180195/sakinat)"})
                with urllib.request.urlopen(req, timeout=960) as r:
                    root = json.loads(r.read())
                if "remark" in root and "error" in str(root["remark"]).lower():
                    raise RuntimeError(str(root["remark"])[:200])
                if not root.get("elements"):
                    raise RuntimeError("bo'sh javob")
                print(f"{iso}: {url} {len(root['elements'])} obyekt, {time.time() - t0:.0f} s", flush=True)
                return root["elements"]
            except Exception as e:  # keyingi server
                print(f"{iso}: {url} {type(e).__name__}: {str(e)[:160]} ({time.time() - t0:.0f} s)", flush=True)
        time.sleep(60 * (attempt + 1))
    return None


def dist(a, b, c, d):
    r = 6371000.0
    p1, p2 = math.radians(a), math.radians(c)
    dp, dl = p2 - p1, math.radians(d - b)
    return 2 * r * math.asin(math.sqrt(math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2))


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


def dedup(items):
    items.sort(key=lambda i: (not i[2], not i[3], i[0]))
    cell = 0.001
    grid = {}
    kept = []
    for it in items:
        cx, cy = math.floor(it[4] / cell), math.floor(it[5] / cell)
        near = any(
            dist(it[4], it[5], o[4], o[5]) < DEDUP_M
            for dx in (-1, 0, 1) for dy in (-1, 0, 1) for o in grid.get((cx + dx, cy + dy), ())
        )
        if near:
            continue
        grid.setdefault((cx, cy), []).append(it)
        kept.append(it)
    return kept


def country_body(iso, rows):
    return json.dumps({"v": 1, "iso": iso, "m": rows}, ensure_ascii=False, separators=(",", ":"))


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    isos = [l.split("#")[0].strip().upper() for l in COUNTRIES.read_text(encoding="utf-8").splitlines()]
    isos = [i for i in isos if i]
    index_path = OUT / "index.json"
    old_index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.exists() else {"countries": {}}
    today = dt.date.today().isoformat()
    index = {"v": 1, "generated": today, "countries": {}}
    changed = []
    for iso in isos:
        old = old_index["countries"].get(iso)
        elements = download(iso)
        if elements is None:
            print(f"{iso}: yuklanmadi — eski fayl qoladi", flush=True)
            if old:
                index["countries"][iso] = old
            continue
        items = dedup(items_of(elements))
        items.sort(key=lambda i: i[0])
        rows = [[i[0], i[1], round(i[4], 6), round(i[5], 6)] for i in items]
        if old and len(rows) < old["count"] * (1 - MAX_DROP):
            print(f"{iso}: {len(rows)} < {old['count']} (-{MAX_DROP:.0%} dan ko'p) — chala javob deb hisoblandi, eski fayl qoladi", flush=True)
            index["countries"][iso] = old
            continue
        body = country_body(iso, rows)
        sha = hashlib.sha1(body.encode("utf-8")).hexdigest()
        if old and old.get("sha1") == sha:
            index["countries"][iso] = old
            continue
        (OUT / f"{iso}.json").write_text(body, encoding="utf-8")
        index["countries"][iso] = {
            "file": f"{iso}.json",
            "count": len(rows),
            "sha1": sha,
            "updated": today,
            "cells": sorted({f"{math.floor(r[2])}_{math.floor(r[3])}" for r in rows}),
        }
        changed.append(f"{iso} {old['count'] if old else 0}->{len(rows)}")
        time.sleep(5)  # ochiq serverlarga hurmat
    # Index faqat biror davlat o'zgarganda yoziladi (aks holda faqat sana o'zgarib, behuda commit bo'lmasin)
    if changed or set(index["countries"]) != set(old_index.get("countries", {})):
        index_path.write_text(json.dumps(index, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print("O'zgarganlar:", ", ".join(changed) if changed else "yo'q", flush=True)


if __name__ == "__main__":
    main()
