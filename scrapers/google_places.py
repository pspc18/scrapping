"""Google Places API (New) - Text Search. Needs GOOGLE_PLACES_API_KEY in .env.

Official API (no HTML scraping of Google Maps, which breaks Google's terms and gets blocked).
Returns up to 60 results per query (3 pages of 20).
"""
import time
import requests

import config

URL = "https://places.googleapis.com/v1/places:searchText"
FIELDS = ",".join([
    "places.id", "places.displayName", "places.formattedAddress", "places.addressComponents",
    "places.nationalPhoneNumber", "places.internationalPhoneNumber", "places.websiteUri",
    "places.location", "places.rating", "places.userRatingCount", "places.googleMapsUri",
    "places.primaryTypeDisplayName", "places.businessStatus", "nextPageToken",
])


def search(text, region_code=None, max_pages=3, log=print):
    if not config.GOOGLE_PLACES_API_KEY:
        raise RuntimeError("GOOGLE_PLACES_API_KEY .env me set nahi hai")
    headers = {"X-Goog-Api-Key": config.GOOGLE_PLACES_API_KEY, "X-Goog-FieldMask": FIELDS,
               "Content-Type": "application/json"}
    body = {"textQuery": text, "pageSize": 20, "languageCode": "en"}
    if region_code:
        body["regionCode"] = region_code.lower()
    results = []
    for _ in range(max_pages):
        r = requests.post(URL, json=body, headers=headers, timeout=30)
        if r.status_code != 200:
            raise RuntimeError(f"Google Places error {r.status_code}: {r.text[:300]}")
        data = r.json()
        results += data.get("places", [])
        token = data.get("nextPageToken")
        if not token:
            break
        body["pageToken"] = token
        time.sleep(2)
    return results


def _comp(components, *types):
    for t in types:
        for c in components:
            if t in c.get("types", []):
                return c.get("longText")
    return None


def parse_place(p):
    if p.get("businessStatus") == "CLOSED_PERMANENTLY":
        return None
    comps = p.get("addressComponents", [])
    cc = None
    for c in comps:
        if "country" in c.get("types", []):
            cc = c.get("shortText")
    loc = p.get("location", {})
    return {
        "firm_name": (p.get("displayName") or {}).get("text"),
        "raw_phones": [p.get("internationalPhoneNumber"), p.get("nationalPhoneNumber")],
        "raw_whatsapp": None,
        "email": None,
        "website": p.get("websiteUri"),
        "address": p.get("formattedAddress"),
        "area": _comp(comps, "sublocality_level_1", "sublocality", "neighborhood"),
        "city": _comp(comps, "locality", "postal_town"),
        "district": _comp(comps, "administrative_area_level_3", "administrative_area_level_2"),
        "state": _comp(comps, "administrative_area_level_1"),
        "country": _comp(comps, "country"),
        "country_code": cc,
        "postcode": _comp(comps, "postal_code"),
        "latitude": loc.get("latitude"),
        "longitude": loc.get("longitude"),
        "category": (p.get("primaryTypeDisplayName") or {}).get("text"),
        "rating": p.get("rating"),
        "reviews": p.get("userRatingCount"),
        "maps_url": p.get("googleMapsUri"),
        "source": "google",
        "source_id": p.get("id"),
    }
