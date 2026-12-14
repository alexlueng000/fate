"""Offline search over GeoNames cities (CC BY 4.0, https://www.geonames.org/)."""
import os
import re
from threading import Lock
from functools import lru_cache
from unicodedata import normalize
from zoneinfo import available_timezones

from geonamescache import GeonamesCache

POPULAR = {
    1668341: "臺北 台北", 1668399: "臺中 台中", 1673820: "高雄",
    1819729: "香港", 1821274: "澳門 澳门 Macao", 1880252: "新加坡 星加坡",
    1735161: "吉隆坡", 1816670: "北京", 1796236: "上海", 1809858: "廣州 广州",
    1795565: "深圳", 5128581: "紐約 纽约 NYC", 5368361: "洛杉磯 洛杉矶",
    5391959: "舊金山 旧金山 三藩市", 6167865: "多倫多 多伦多", 6173331: "溫哥華 温哥华",
    2643743: "倫敦 伦敦", 2147714: "悉尼 雪梨", 2158177: "墨爾本 墨尔本",
    1850147: "東京 东京",
}


def key(text):
    return normalize("NFKC", text).strip().casefold()


_catalog_lock = Lock()


def catalog():
    # Only one thread should load the full dataset during a cold start.
    with _catalog_lock:
        return _load_catalog()


@lru_cache(maxsize=1)
def _load_catalog():
    zones = available_timezones()
    rows = {}
    for city in GeonamesCache().get_cities().values():
        if city["timezone"] not in zones:
            continue
        uid = city["geonameid"]
        aliases = POPULAR.get(uid, "").split()
        name = city["name"]
        if aliases:
            name = f"{aliases[0]} {name}"
        label = f"{name} · {city['countrycode']} {city['admin1code']}"
        names = {key(city["name"]), key(label), *map(key, aliases)}
        if uid == 5128581:
            names.add("new york")
        names.update(key(x) for x in city["alternatenames"] if re.search("[一-鿿]", x))
        names.update(x + "市" for x in aliases if re.fullmatch("[一-鿿]+", x))
        rows[uid] = (dict(city_id=uid, label=label.strip(), timezone=city["timezone"],
                          longitude=city["longitude"], latitude=city["latitude"]),
                     tuple(names), city["population"])
    return rows


def allowed_zones():
    return frozenset(z.strip() for z in os.getenv("BAZI_ALLOWED_TIMEZONES", "").split(",") if z.strip())


def search_cities(query):
    return _search(key(query), allowed_zones())


@lru_cache(maxsize=256)
def _search(query, allowed):
    q = query
    rows = catalog()
    if not q:
        return [rows[i][0] for i in POPULAR if i in rows and
                (not allowed or rows[i][0]["timezone"] in allowed)][:8]
    matches = []
    for uid, (city, names, population) in rows.items():
        if allowed and city["timezone"] not in allowed:
            continue
        if q in names:
            rank = 0
        elif any(x.startswith(q) for x in names):
            rank = 1
        else:
            continue
        matches.append((rank, uid not in POPULAR, -population, uid))
    return [rows[item[-1]][0] for item in sorted(matches)[:12]]


def _lookup(label, city_id=None):
    q = key(label)
    rows = catalog()
    if city_id is not None:
        row = rows.get(city_id)
        if row and q in row[1]:
            return row[0]
    elif q:
        hits = [city for city, names, _ in rows.values() if q in names]
        if len(hits) == 1:
            return hits[0]
    raise ValueError("請從搜尋結果選擇出生城市，確認地區與時區。")


def resolve_city(label, city_id=None):
    city = _lookup(label, city_id)
    allowed = allowed_zones()
    if allowed and city["timezone"] not in allowed:
        raise ValueError("這個出生地暫未開放排盤。")
    return city
