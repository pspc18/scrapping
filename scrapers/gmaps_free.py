"""Free Google Maps scraper using Playwright + local Chrome/Edge (no API key needed).

Optimized for speed, high coverage, and low request volume:
- Blocks images/fonts/media to load 2-3x faster with minimal bandwidth.
- Scrolls the full results feed until the end of the list (up to ~120 results/query).
- Clicks cards in-place inside the results panel (no full page reloads per lead).
- Skips already-stored leads before clicking.
"""
import random
import re
import time
from urllib.parse import quote_plus

from playwright.sync_api import sync_playwright

import db

SOURCE_NAME = "gmaps_free"
_PLACE_ID_RE = re.compile(r"!1s(0x[0-9a-fA-F]+:0x[0-9a-fA-F]+)")
_COORD_RE = re.compile(r"@(-?\d+\.\d+),(-?\d+\.\d+)")
_COORD_3D4D_RE = re.compile(r"!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)")
_IN_PIN_RE = re.compile(r"\b(\d{6})\b")


def _launch_browser(pw):
    """Launch installed Chrome or Edge in low-CPU headless mode, falling back to Chromium."""
    args = [
        "--disable-blink-features=AutomationControlled",
        "--no-sandbox",
        "--disable-dev-shm-usage",
        "--disable-gpu",
        "--disable-software-rasterizer",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-default-apps",
        "--disable-sync",
        "--mute-audio",
        "--no-first-run",
        "--renderer-process-limit=2",
    ]
    for ch in ("chrome", "msedge", None):
        try:
            kw = {"headless": True, "args": args}
            if ch:
                kw["channel"] = ch
            return pw.chromium.launch(**kw)
        except Exception:
            continue
    raise RuntimeError("Could not launch Chrome, Edge, or Chromium via Playwright")


def _extract_source_id(href, name):
    m = _PLACE_ID_RE.search(href or "")
    if m:
        return m.group(1)
    clean = (href or "").split("?")[0]
    return clean[:255] if clean else (name or "")[:255]


def _extract_coords(url):
    m = _COORD_3D4D_RE.search(url or "") or _COORD_RE.search(url or "")
    if m:
        return float(m.group(1)), float(m.group(2))
    return None, None


def parse_address_parts(address, default_state=None, default_district=None, default_city=None, country_name=None):
    """Split a Google Maps address into area, city, district, state, postcode."""
    area = city = state = postcode = None
    district = default_district
    if not address:
        return area, default_city, district, default_state, postcode

    pin_m = _IN_PIN_RE.search(address)
    if pin_m:
        postcode = pin_m.group(1)

    parts = [p.strip() for p in address.split(",") if p.strip()]
    if parts and country_name and parts[-1].lower() == country_name.lower():
        parts.pop()
    elif parts and parts[-1].lower() in ("india", "united states", "usa", "uk", "united kingdom"):
        parts.pop()

    if parts:
        last = _IN_PIN_RE.sub("", parts[-1]).strip()
        if last:
            state = last
        parts.pop()

    if parts:
        city = _IN_PIN_RE.sub("", parts[-1]).strip() or None
        parts.pop()

    if parts:
        area = parts[-1][:150]

    state = state or default_state
    city = city or default_city
    if not district and city:
        district = city
    return area, city, district, state, postcode


class FreeGMapsSession:
    """Reusable Playwright browser session for scraping multiple queries in one job."""

    RECYCLE_EVERY = 20

    def __init__(self, log=print):
        self.log = log
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None
        self._query_count = 0

    def _open_browser(self):
        self._browser = _launch_browser(self._pw)
        self._context = self._browser.new_context(
            locale="en-US",
            viewport={"width": 1280, "height": 900},
            user_agent=(
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        )
        # Block heavy assets & telemetry scripts to cut CPU and bandwidth by 60%+
        def _route_filter(route):
            req = route.request
            if req.resource_type in ("image", "media", "font"):
                return route.abort()
            u = req.url
            if any(x in u for x in ("/log?", "google-analytics.com", "googletagmanager.com", "doubleclick.net", "youtube.com")):
                return route.abort()
            return route.continue_()

        self._context.route("**/*", _route_filter)
        self._page = self._context.new_page()

    def _close_browser(self):
        for obj in (self._context, self._browser):
            try:
                if obj:
                    obj.close()
            except Exception:
                pass
        self._context = None
        self._browser = None
        self._page = None

    def _maybe_recycle(self):
        self._query_count += 1
        if self._query_count % self.RECYCLE_EVERY == 0:
            self.log("Recycling browser session to free RAM/CPU...")
            self._close_browser()
            self._open_browser()

    def __enter__(self):
        self._pw = sync_playwright().start()
        self._open_browser()
        return self

    def __exit__(self, exc_type, exc, tb):
        self._close_browser()
        try:
            if self._pw:
                self._pw.stop()
        except Exception:
            pass

    def _scroll_results(self, max_scrolls=60, stop_check=None):
        feed = self._page.locator('div[role="feed"]')
        if not feed.count():
            return
        try:
            feed.first.hover()
        except Exception:
            pass
        prev_count = 0
        stagnant = 0
        for _ in range(max_scrolls):
            if stop_check:
                stop_check()
            try:
                feed.first.evaluate("el => el.scrollTop = el.scrollHeight")
                self._page.mouse.wheel(0, 1400)
            except Exception:
                break
            self._page.wait_for_timeout(1150)
            if self._page.locator("text=You've reached the end of the list").count():
                break
            count = self._page.locator('a[href*="/maps/place/"]').count()
            if count == prev_count:
                stagnant += 1
                if stagnant >= 4:
                    break
            else:
                stagnant = 0
                prev_count = count

    def _wait_for_panel(self, expected_name, prev_h1, sid, timeout_ms=3000):
        """Wait briefly for the in-place side panel to update to the clicked place."""
        deadline = time.time() + (timeout_ms / 1000.0)
        h1 = self._page.locator("h1.DUwDvf")
        while time.time() < deadline:
            if sid and sid in self._page.url:
                return True
            if h1.count():
                cur = h1.first.inner_text().strip()
                if cur and cur != prev_h1 and cur.lower() != "results":
                    return True
                if expected_name and cur and expected_name.lower()[:12] in cur.lower():
                    return True
            self._page.wait_for_timeout(250)
        return False

    def search(self, query, country_name, country_code, state=None, district=None, city=None,
               seen_ids=None, max_scrolls=25, stop_check=None):
        """Yield parsed lead dicts for a Google Maps search query, skipping duplicates."""
        self._maybe_recycle()
        seen_ids = seen_ids if seen_ids is not None else set()
        url = f"https://www.google.com/maps/search/{quote_plus(query)}?hl=en"
        page = self._page
        try:
            page.goto(url, timeout=30000, wait_until="domcontentloaded")
            page.wait_for_timeout(2200)
        except Exception as e:
            self.log(f"GMaps load failed for '{query}': {e}")
            return
        if stop_check:
            stop_check()

        if "/maps/place/" in page.url and not page.locator('div[role="feed"]').count():
            sid = _extract_source_id(page.url, query)
            if sid not in seen_ids and not db.lead_exists(SOURCE_NAME, sid, query, state, district):
                seen_ids.add(sid)
                lead = self._scrape_detail_page(sid, None, country_name, country_code, state, district, city)
                if lead:
                    yield lead
            return

        self._scroll_results(max_scrolls=max_scrolls, stop_check=stop_check)
        cards = page.locator('a[href*="/maps/place/"]').all()
        targets = []
        skipped_existing = 0
        for idx, c in enumerate(cards):
            try:
                href = c.get_attribute("href")
                name = c.get_attribute("aria-label")
                if not href:
                    continue
                sid = _extract_source_id(href, name)
                if sid in seen_ids:
                    continue
                seen_ids.add(sid)
                if db.lead_exists(SOURCE_NAME, sid, firm_name=name, state=state, district=district):
                    skipped_existing += 1
                    continue
                targets.append((idx, sid, name, href))
            except Exception:
                continue

        self.log(f"Found {len(targets)} new places (skipped {skipped_existing} duplicates) for '{query}'")

        prev_h1 = ""
        for idx, sid, card_name, href in targets:
            if stop_check:
                stop_check()
            try:
                card = page.locator('a[href*="/maps/place/"]').nth(idx)
                card.scroll_into_view_if_needed(timeout=2000)
                card.click(timeout=3000)
                ok = self._wait_for_panel(card_name, prev_h1, sid, timeout_ms=2800)
                if not ok:
                    page.goto(href, timeout=20000, wait_until="domcontentloaded")
                    page.wait_for_timeout(1200)
                lead = self._scrape_detail_page(sid, card_name, country_name, country_code, state, district, city, fallback_url=href)
                if lead:
                    prev_h1 = lead["firm_name"]
                    yield lead
            except Exception:
                try:
                    page.goto(href, timeout=20000, wait_until="domcontentloaded")
                    page.wait_for_timeout(1200)
                    lead = self._scrape_detail_page(sid, card_name, country_name, country_code, state, district, city, fallback_url=href)
                    if lead:
                        prev_h1 = lead["firm_name"]
                        yield lead
                except Exception:
                    continue
            time.sleep(random.uniform(0.5, 0.9))

    def _scrape_detail_page(self, sid, fallback_name, country_name, country_code, state, district, city, fallback_url=None):
        page = self._page
        name = fallback_name
        h1 = page.locator("h1.DUwDvf")
        if h1.count():
            txt = h1.first.inner_text().strip()
            if txt and txt.lower() != "results":
                name = txt
        if not name:
            return None

        addr = None
        addr_btn = page.locator('button[data-item-id="address"]')
        if addr_btn.count():
            raw_addr = addr_btn.first.get_attribute("aria-label") or ""
            addr = re.sub(r"^Address:\s*", "", raw_addr).strip() or None

        phone = None
        phone_btn = page.locator('button[data-item-id^="phone:tel:"]')
        if phone_btn.count():
            raw_ph = phone_btn.first.get_attribute("aria-label") or ""
            phone = re.sub(r"^Phone:\s*", "", raw_ph).strip() or None

        website = None
        web_link = page.locator('a[data-item-id="authority"]')
        if web_link.count():
            website = web_link.first.get_attribute("href")

        category = None
        cat_btn = page.locator("button.DkEaL")
        if cat_btn.count():
            category = cat_btn.first.inner_text().strip() or None

        rating = reviews = None
        rev_box = page.locator("div.F7nice")
        if rev_box.count():
            txt = rev_box.first.inner_text().replace("\n", " ").strip()
            rm = re.search(r"(\d\.\d)", txt)
            if rm:
                rating = float(rm.group(1))
            cm = re.search(r"\(([\d,]+)\)", txt)
            if cm:
                reviews = int(cm.group(1).replace(",", ""))

        src_url = fallback_url if "/maps/place/" in (fallback_url or "") else page.url
        lat, lon = _extract_coords(src_url) or _extract_coords(page.url)
        if lat is None:
            lat, lon = _extract_coords(page.url)
        area, parsed_city, parsed_dist, parsed_state, postcode = parse_address_parts(
            addr, default_state=state, default_district=district, default_city=city, country_name=country_name
        )

        return {
            "firm_name": name,
            "raw_phones": [phone] if phone else [],
            "raw_whatsapp": None,
            "email": None,
            "website": website,
            "address": addr,
            "area": area,
            "city": parsed_city,
            "district": parsed_dist,
            "state": parsed_state,
            "country": country_name,
            "country_code": country_code,
            "postcode": postcode,
            "latitude": lat,
            "longitude": lon,
            "category": category,
            "rating": rating,
            "reviews": reviews,
            "maps_url": (src_url or page.url).split("?")[0][:500],
            "source": SOURCE_NAME,
            "source_id": sid,
        }
