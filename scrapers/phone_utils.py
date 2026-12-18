"""Phone normalisation + WhatsApp detection."""
import re
import phonenumbers
from phonenumbers import PhoneNumberType, number_type

WA_LINK_RE = re.compile(
    r"(?:wa\.me/|api\.whatsapp\.com/send/?\?phone=|whatsapp\.com/send/?\?phone=|whatsapp://send\?phone=)\+?(\d{7,15})",
    re.I,
)
PHONE_TEXT_RE = re.compile(r"(?:\+|00)?\d[\d\s\-().]{7,18}\d")


def split_numbers(raw):
    """OSM/Google can store several numbers in one field: '+91 98..;+91 99..'"""
    if not raw:
        return []
    parts = re.split(r"[;,/|]|\s{2,}", str(raw))
    return [p.strip() for p in parts if re.search(r"\d{6,}", re.sub(r"\D", "", p) or "")]


def normalize(raw, country_code=None):
    """Returns (e164, is_mobile) or (None, False)."""
    if not raw:
        return None, False
    raw = str(raw).strip()
    region = (country_code or "").upper() or None
    try:
        num = phonenumbers.parse(raw, None if raw.startswith("+") else region)
    except phonenumbers.NumberParseException:
        return None, False
    if not phonenumbers.is_possible_number(num):
        return None, False
    e164 = phonenumbers.format_number(num, phonenumbers.PhoneNumberFormat.E164)
    t = number_type(num)
    is_mobile = t in (PhoneNumberType.MOBILE, PhoneNumberType.FIXED_LINE_OR_MOBILE)
    return e164, is_mobile


def pick_numbers(raw_values, country_code=None):
    """From several raw phone strings return (display_phone, e164, whatsapp, wa_status).

    WhatsApp logic:
      * explicit WhatsApp number (OSM contact:whatsapp tag / wa.me link) -> 'verified'
      * otherwise first MOBILE number -> 'probable' (most Indian mobile numbers use WhatsApp,
        but it cannot be confirmed without WhatsApp itself)
    """
    first_disp, first_e164, mobile = None, None, None
    for raw in raw_values:
        for part in split_numbers(raw):
            e164, is_mob = normalize(part, country_code)
            if not e164:
                continue
            if not first_e164:
                first_disp, first_e164 = part, e164
            if is_mob and not mobile:
                mobile = e164
    return first_disp, first_e164, mobile, ("probable" if mobile else "none")


def whatsapp_from_text(text):
    """Find wa.me / api.whatsapp.com numbers inside html/text."""
    if not text:
        return []
    return ["+" + m for m in dict.fromkeys(WA_LINK_RE.findall(text))]
