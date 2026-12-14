"""Offline search over GeoNames cities (CC BY 4.0, https://www.geonames.org/)."""
import os
import re
from collections import Counter
from typing import NamedTuple
from threading import Lock
from functools import lru_cache
from unicodedata import combining, normalize
from zoneinfo import available_timezones

from geonamescache import GeonamesCache
from opencc import OpenCC
from .regions import ALIASES, PROVINCES, REGIONS, SPECIAL, countries

POPULAR = {
    1668341: "臺北 台北", 1668399: "臺中 台中", 1673820: "高雄",
    1819729: "香港", 1821274: "澳門 澳门 Macao", 1880252: "新加坡 星加坡",
    1735161: "吉隆坡", 1816670: "北京", 1796236: "上海", 1809858: "廣州 广州",
    1795565: "深圳", 5128581: "紐約 纽约 NYC", 5368361: "洛杉磯 洛杉矶",
    5391959: "舊金山 旧金山 三藩市", 6167865: "多倫多 多伦多", 6173331: "溫哥華 温哥华",
    2643743: "倫敦 伦敦", 2147714: "悉尼 雪梨", 2158177: "墨爾本 墨尔本",
    1850147: "東京 东京",
}


class CityRow(NamedTuple):
    location: dict
    names: tuple[str, ...]
    population: int
    area: str
    labels: list[str]


def key(text):
    text = normalize("NFKC", text).casefold().replace("臺", "台")
    if not text.isascii():
        text = "".join(c for c in normalize("NFD", text) if not combining(c))
    if "°" in text:
        return text
    return re.sub(r"[\s,·.，、'’_-]+", "", text)


_catalog_lock = Lock()


def catalog():
    with _catalog_lock:
        return _load_catalog()


@lru_cache(maxsize=1)
def _load_catalog():
    zones = available_timezones()
    geo = GeonamesCache()
    states = geo.get_us_states()
    country_data = geo.get_countries()
    simplified = OpenCC("t2s").convert
    traditional = OpenCC("s2t").convert
    rows = {}
    areas = {}
    for city in geo.get_cities().values():
        if city["timezone"] not in zones:
            continue
        uid, cc, code = city["geonameid"], city["countrycode"], city["admin1code"]
        area = cc + code
        if area not in areas:
            country = SPECIAL.get(cc) or tuple(loc.get(cc, country_data[cc]["name"]) for loc in countries())
            state = states.get(code, {}).get("name", "") if cc == "US" else ""
            region = REGIONS.get(cc, {}).get(code, state)
            if cc == "CN" and code in PROVINCES:
                region = PROVINCES[code]
                if code not in {"13", "14", "16", "20", "21", "22", "23", "28", "33"}:
                    region += "省"
            divisions = (region, traditional(region) if region else "")
            prefixes = [cc, *country, country_data[cc]["name"], *divisions, *ALIASES.get(area, [])]
            if state:
                prefixes.extend([state, code])
            prefixes.extend(x[:-1] for x in divisions if x.endswith(("省", "州")))
            areas[area] = (country, divisions, {key(x) for x in prefixes if x})

        country, divisions, _ = areas[area]
        aliases = POPULAR.get(uid, "").split()
        native = [x for x in city["alternatenames"] if re.fullmatch("[一-鿿]+", x)]
        english = city["name"]
        chinese = next(iter(aliases or native), "")
        if cc == "TW" and uid in {1668341, 1668399, 1673820, 1668355, 12908892}:
            chinese = chinese.removesuffix("市") + "市"
        names = {key(english), *map(key, aliases)}
        # Accept previously saved labels even after the display format changes.
        old = f"{aliases[0]} {english}" if aliases else english
        names.add(key(f"{old} · {cc} {code}"))
        if uid == 5128581:
            names.add("newyork")
        for name in native + aliases:
            if re.fullmatch("[一-鿿]+", name):
                names.update([key(name), key(simplified(name)), key(traditional(name))])
        if cc in {"CN", "TW"} or aliases:
            names.update([x + "市" for x in names if re.fullmatch("[一-鿿]+", x) and not x.endswith("市")])
        local = simplified(chinese) if chinese else english
        hant = traditional(local) if chinese else english
        if cc == "TW":
            hant = hant.replace("台", "臺")
        if uid == 2147714:
            hant = "雪梨"
        labels = []
        for name, division, nation in zip((local, hant), divisions, country):
            label = " · ".join(dict.fromkeys(x for x in (name, division, nation) if x))
            labels.append(label)
            names.add(key(label))
        record = dict(city_id=uid, timezone=city["timezone"], longitude=city["longitude"], latitude=city["latitude"])
        rows[uid] = CityRow(record, tuple(names), city["population"], area, labels)

    # Use actual coordinates only when the displayed region and city still
    # collide. Never guess between settlements with identical names.
    for index in (0, 1):
        counts = Counter(row.labels[index] for row in rows.values())
        for uid, row in rows.items():
            label = row.labels[index]
            if counts[label] > 1:
                lat, lng = row.location["latitude"], row.location["longitude"]
                label += f" ({lat:.4f}°, {lng:.4f}°)"
                row.labels[index] = label
                rows[uid] = row._replace(names=(*row.names, key(label)))
    return rows, areas


def allowed_zones():
    return frozenset(z.strip() for z in os.getenv("BAZI_ALLOWED_TIMEZONES", "").split(",") if z.strip())


def search_cities(query, language="zh-Hant"):
    return _search(key(query), allowed_zones(), language == "zh-Hans")


def _qualified(q, areas):
    # Strip geographic qualifiers only in the corresponding region. A city
    # name can itself start with a province, so keep the original query too.
    result = {}
    for area, (_, _, prefixes) in areas.items():
        parts = {q}
        for _ in range(2):
            extra = set()
            for part in parts:
                for prefix in prefixes:
                    if len(part) > len(prefix):
                        if part.startswith(prefix):
                            extra.add(part[len(prefix):])
                        if part.endswith(prefix):
                            extra.add(part[:-len(prefix)])
            if not extra - parts:
                break
            parts.update(extra)
        if len(parts) > 1:
            result[area] = tuple(parts)
    return result


@lru_cache(maxsize=256)
def _search(q, allowed, hans):
    rows, areas = catalog()
    def display(uid):
        row = rows[uid]
        return dict(row.location, label=row.labels[0 if hans else 1])
    if not q:
        return [display(i) for i in POPULAR if i in rows and
                (not allowed or rows[i].location["timezone"] in allowed)][:8]
    qualified = _qualified(q, areas)
    matches = []
    for uid, (city, names, population, area, _) in rows.items():
        if allowed and city["timezone"] not in allowed:
            continue
        parts = qualified.get(area)
        if q in names:
            rank = 0
        elif parts and any(x in names for x in parts):
            rank = 1
        elif any(x.startswith(q) for x in names):
            rank = 2
        elif parts and any(x.startswith(parts) for x in names):
            rank = 3
        else:
            continue
        matches.append((rank, uid not in POPULAR, -population, uid))
    return [display(item[-1]) for item in sorted(matches)[:12]]


def resolve_city(label, city_id=None):
    q = key(label)
    rows, areas = catalog()
    parts = {} if city_id in rows and q in rows[city_id].names else _qualified(q, areas)
    hits = []
    candidates = [rows.get(city_id)] if city_id is not None else rows.values()
    for row in candidates:
        if row is None:
            continue
        city, names, _, area, labels = row
        if q and (q in names or any(x in names for x in parts.get(area, ()))):
            hits.append(dict(city, label=label if label in labels else labels[1]))
    if len(hits) != 1:
        raise ValueError("請從搜尋結果選擇出生城市，確認地區與時區。")
    allowed = allowed_zones()
    if allowed and hits[0]["timezone"] not in allowed:
        raise ValueError("這個出生地暫未開放排盤。")
    return hits[0]
