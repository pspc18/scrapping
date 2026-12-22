"""Visits a lead's own website to find WhatsApp links, emails and phone numbers."""
import re
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

import config
from .phone_utils import whatsapp_from_text

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
BAD_EMAIL_HINTS = ("example.", "sentry", "wixpress", ".png", ".jpg", ".webp", "@2x", "domain.com")
SKIP_HOSTS = ("facebook.com", "instagram.com", "youtube.com", "twitter.com", "x.com",
              "linkedin.com", "justdial.com", "google.com")

HEADERS = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                         "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}


def _get(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=6, allow_redirects=True)
        if r.ok and "text/html" in r.headers.get("content-type", "text/html"):
            return r.text[:250_000]
    except requests.RequestException:
        pass
    return ""


def crawl(website):
    """Returns dict(whatsapp=[...], emails=[...], phones=[...]) - best effort, never raises."""
    out = {"whatsapp": [], "emails": [], "phones": []}
    if not website:
        return out
    if not website.startswith("http"):
        website = "http://" + website
    wa_direct = whatsapp_from_text(website)
    if wa_direct:
        out["whatsapp"] = wa_direct
        return out
    host = urlparse(website).netloc.lower()
    if any(h in host for h in SKIP_HOSTS):
        return out

    pages = [website]
    html = _get(website)
    if not html:
        return out
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if re.search(r"contact|about|reach", href, re.I):
            full = urljoin(website, href)
            if urlparse(full).netloc.lower() == host and full not in pages:
                pages.append(full)
        if len(pages) >= 3:
            break

    parsed = [(html, soup)]
    for p in pages[1:]:
        sub_html = _get(p)
        if sub_html:
            parsed.append((sub_html, BeautifulSoup(sub_html, "html.parser")))
    for t, s in parsed:
        out["whatsapp"] += whatsapp_from_text(t)
        for e in EMAIL_RE.findall(t):
            e = e.strip(".").lower()
            if not any(b in e for b in BAD_EMAIL_HINTS):
                out["emails"].append(e)
        for a in s.select('a[href^="tel:"]'):
            out["phones"].append(a["href"][4:])
    for k in out:
        out[k] = list(dict.fromkeys(out[k]))[:5]
    return out
