"""OpenStreetMap (Overpass API) source - free, worldwide, no API key.

Used for two things:
  1. Listing administrative areas (states / districts) of any country.
  2. Fetching libraries + self-study centres inside an area with phone, address, website.
"""
import time
import requests

import config
import db

HEADERS = {"User-Agent": config.USER_AGENT}

# admin_level used for "state" and "district" in common countries (OSM conventions)
ADMIN_LEVELS = {
    "IN": (4, 5), "PK": (4, 5), "BD": (4, 5), "NP": (4, 6), "LK": (4, 5),
    "US": (4, 6), "GB": (4, 6), "CA": (4, 6), "AU": (4, 6), "AE": (4, 6),
    "DE": (4, 6), "FR": (4, 6), "ID": (4, 5), "PH": (4, 6), "NG": (4, 6),
    "KE": (4, 6), "MY": (4, 6), "SA": (4, 6), "ZA": (4, 6), "BR": (4, 8),
}
DEFAULT_LEVELS = (4, 6)

_last_call = [0.0]


def levels_for(cc):
    return ADMIN_LEVELS.get((cc or "").upper(), DEFAULT_LEVELS)


def overpass(q, log=print, retries=3):
    """Run an Overpass QL query, rotating mirrors and backing off when busy."""
    last_err = None
    for attempt in range(retries):
        for url in config.OVERPASS_URLS:
            wait = 1.5 - (time.time() - _last_call[0])
            if wait > 0:
                time.sleep(wait)
            try:
                _last_call[0] = time.time()
                r = requests.post(url, data={"data": q}, headers=HEADERS, timeout=200)
                if r.status_code == 200:
                    return r.json().get("elements", [])
                last_err = f"HTTP {r.status_code} from {url}"
            except (requests.RequestException, ValueError) as e:
                last_err = f"{type(e).__name__} from {url}"
            log(f"Overpass busy ({last_err}), trying next server...")
        time.sleep(10 * (attempt + 1))
    raise RuntimeError(f"Overpass failed: {last_err}")


def _esc(s):
    return s.replace("\\", "\\\\").replace('"', '\\"')


def country_area_id(cc, log=print):
    key = f"country:{cc.upper()}"
    cached = db.cache_get(key)
    if cached:
        return cached
    els = overpass(f'[out:json][timeout:60];rel["boundary"="administrative"]["admin_level"="2"]'
                   f'["ISO3166-1"="{cc.upper()}"];out ids tags;', log)
    if not els:
        raise RuntimeError(f"Country {cc} not found in OpenStreetMap")
    aid = 3600000000 + els[0]["id"]
    db.cache_set(key, aid)
    return aid


def sub_areas(parent_area_id, level, log=print):
    """List admin areas of given level inside a parent area -> [{name, area_id}]"""
    key = f"sub:{parent_area_id}:{level}"
    cached = db.cache_get(key)
    if cached is not None:
        return cached
    els = overpass(
        f'[out:json][timeout:120];area(id:{parent_area_id})->.p;'
        f'rel(area.p)["boundary"="administrative"]["admin_level"="{level}"];out ids tags;', log)
    res = []
    for e in els:
        t = e.get("tags", {})
        name = t.get("name:en") or t.get("name")
        if name:
            res.append({"name": name, "local_name": t.get("name"), "area_id": 3600000000 + e["id"]})
    res.sort(key=lambda x: x["name"])
    db.cache_set(key, res)
    return res


def find_named(areas, name):
    n = name.strip().lower()
    for a in areas:
        if n in (a["name"].lower(), (a.get("local_name") or "").lower()):
            return a
    for a in areas:  # loose match e.g. "Jaipur" vs "Jaipur District"
        if n in a["name"].lower() or a["name"].lower() in n:
            return a
    return None


def fetch_libraries(area_id, log=print):
    rx = _esc(config.OSM_NAME_REGEX)
    q = f"""[out:json][timeout:180];
area(id:{area_id})->.a;
(
  nwr["amenity"="library"](area.a);
  nwr["amenity"~"^(study_hall|coworking_space)$"](area.a);
  nwr["name"~"{rx}",i][~"^(amenity|office|shop|building|leisure|education)$"~"."](area.a);
  nwr["name:en"~"{rx}",i][~"^(amenity|office|shop|building|leisure|education)$"~"."](area.a);
);
out center tags;"""
    return overpass(q, log)


def _first(t, *keys):
    for k in keys:
        v = t.get(k)
        if v:
            return v.strip()
    return None


def reverse_geocode(lat, lon):
    """Nominatim reverse lookup (cached, max 1 req/sec) for elements without address."""
    key = f"rev:{round(float(lat), 4)},{round(float(lon), 4)}"
    cached = db.cache_get(key)
    if cached is not None:
        return cached
    time.sleep(1.1)
    try:
        r = requests.get(f"{config.NOMINATIM_URL}/reverse",
                         params={"lat": lat, "lon": lon, "format": "jsonv2",
                                 "addressdetails": 1, "accept-language": "en"},
                         headers=HEADERS, timeout=20)
        data = r.json() if r.ok else {}
    except (requests.RequestException, ValueError):
        data = {}
    res = {"display": data.get("display_name"), "address": data.get("address", {})}
    db.cache_set(key, res)
    return res


def parse_element(e, country, cc, state=None, district=None):
    t = e.get("tags", {})
    name = _first(t, "name:en", "name", "official_name", "operator")
    if not name:
        return None
    lat = e.get("lat") or (e.get("center") or {}).get("lat")
    lon = e.get("lon") or (e.get("center") or {}).get("lon")

    parts = [t.get("addr:housenumber"), t.get("addr:street"), t.get("addr:place"),
             t.get("addr:neighbourhood"), t.get("addr:suburb"), t.get("addr:city"),
             t.get("addr:district"), t.get("addr:state"), t.get("addr:postcode")]
    address = t.get("addr:full") or ", ".join(dict.fromkeys(p for p in parts if p)) or None
    area = _first(t, "addr:suburb", "addr:neighbourhood", "addr:place")
    city = _first(t, "addr:city", "addr:town", "addr:village")
    postcode = t.get("addr:postcode")

    if lat and lon and (not address or "," not in address or not city):
        rev = reverse_geocode(lat, lon)
        a = rev.get("address", {})
        address = address or rev.get("display")
        city = city or a.get("city") or a.get("town") or a.get("village") or a.get("county")
        area = area or a.get("suburb") or a.get("neighbourhood") or a.get("road")
        postcode = postcode or a.get("postcode")
        state = state or a.get("state")
        district = district or a.get("state_district") or a.get("county")

    return {
        "firm_name": name,
        "raw_phones": [_first(t, "contact:mobile", "mobile"), _first(t, "phone", "contact:phone")],
        "raw_whatsapp": _first(t, "contact:whatsapp", "whatsapp"),
        "email": _first(t, "email", "contact:email"),
        "website": _first(t, "website", "contact:website", "url"),
        "address": address,
        "area": area,
        "city": city,
        "district": district or t.get("addr:district"),
        "state": state or t.get("addr:state"),
        "country": country,
        "country_code": cc,
        "postcode": postcode,
        "latitude": lat,
        "longitude": lon,
        "category": t.get("amenity") or t.get("office") or t.get("shop") or "library",
        "maps_url": f"https://www.openstreetmap.org/{e['type']}/{e['id']}",
        "source": "osm",
        "source_id": f"{e['type']}/{e['id']}",
    }
