"""Central configuration. Values can be overridden in the .env file."""
import os
from dotenv import load_dotenv

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
load_dotenv(os.path.join(BASE_DIR, ".env"))

DB_HOST = os.getenv("DB_HOST", "localhost")
DB_PORT = int(os.getenv("DB_PORT", "3306"))
DB_USER = os.getenv("DB_USER", "root")
DB_PASSWORD = os.getenv("DB_PASSWORD", "rootpassword")
DB_NAME = os.getenv("DB_NAME", "leads")

# Defaults used when inserting scrapped leads into CRM `pre_leads` table
CRM_USER_ID = int(os.getenv("CRM_USER_ID", "1"))
CRM_ENQUIRY_TYPE = int(os.getenv("CRM_ENQUIRY_TYPE", "1"))              # 1 = Client
CRM_ENQUIRY_STATUS_NAME = os.getenv("CRM_ENQUIRY_STATUS_NAME", "New").strip() or "New"
_raw_status_id = os.getenv("CRM_ENQUIRY_STATUS_ID", "").strip()
CRM_ENQUIRY_STATUS_ID = int(_raw_status_id) if _raw_status_id.isdigit() else None
BATCH_SYNC_SIZE = int(os.getenv("BATCH_SYNC_SIZE", "100"))

# CRM department_id mapping (matches resources/views/enquiry/list.blade.php)
DEPARTMENT_LABELS = {
    1: "School",
    2: "Coaching",
    3: "Library",
    4: "Hostel",
    5: "Website",
    6: "CRM",
    7: "Custom",
    8: "Clinic",
}

DEPARTMENT_MAP = {
    "school": 1,
    "coaching": 2,
    "library": 3,
    "hostel": 4,
    "website": 5,
    "crm": 6,
    "custom": 7,
    "offset": 7,
    "clinic": 8,
    "hospital": 8,
}


def resolve_department_id(business_type):
    bt = (business_type or "").strip().lower()
    if bt in DEPARTMENT_MAP:
        return DEPARTMENT_MAP[bt]
    for key, dept_id in DEPARTMENT_MAP.items():
        if key in bt:
            return dept_id
    return 7  # Custom

# Optional: Google Places API (New) key. Without it the app uses OpenStreetMap (free).
GOOGLE_PLACES_API_KEY = os.getenv("GOOGLE_PLACES_API_KEY", "").strip()

# Public OpenStreetMap endpoints (free, rate limited - be polite)
OVERPASS_URLS = [
    u.strip() for u in os.getenv(
        "OVERPASS_URLS",
        "https://overpass-api.de/api/interpreter,"
        "https://overpass.kumi.systems/api/interpreter,"
        "https://maps.mail.ru/osm/tools/overpass/api/interpreter",
    ).split(",") if u.strip()
]
NOMINATIM_URL = os.getenv("NOMINATIM_URL", "https://nominatim.openstreetmap.org")
USER_AGENT = os.getenv("USER_AGENT", "LibraryLeadsFinder/1.0 (contact: admin@example.com)")

# Visit each lead's website to look for wa.me links / emails / extra phones
CRAWL_WEBSITES = os.getenv("CRAWL_WEBSITES", "1") == "1"

HOST = os.getenv("APP_HOST", "127.0.0.1")
PORT = int(os.getenv("APP_PORT", "5000"))

# Search keywords used for Google search
DEFAULT_KEYWORDS = [
    "self study library",
    "seating library",
    "reading room",
]

BUSINESS_PRESETS = {
    "library": {
        "label": "Library",
        "icon": "bi-book-half",
        "desc": "Self-study libraries & reading rooms",
        "keywords": [
            "self study library",
            "seating library",
            "reading room",
            "study hall",
            "digital library",
            "study point",
        ],
    },
    "coaching": {
        "label": "Coaching",
        "icon": "bi-mortarboard-fill",
        "desc": "Institutes, tuition & exam prep",
        "keywords": [
            "coaching institute",
            "tuition classes",
            "competitive exam coaching",
            "NEET JEE coaching center",
            "UPSC SSC coaching institute",
            "computer training institute",
        ],
    },
    "school": {
        "label": "School",
        "icon": "bi-building-fill",
        "desc": "CBSE, public & play schools",
        "keywords": [
            "CBSE school",
            "public school",
            "international school",
            "high school",
            "convent school",
            "play school preschool",
        ],
    },
    "hostel": {
        "label": "Hostel",
        "icon": "bi-house-door-fill",
        "desc": "Boys/girls hostels & PG stays",
        "keywords": [
            "boys hostel",
            "girls hostel",
            "paying guest accommodation",
            "PG accommodation",
            "student hostel",
        ],
    },
    "clinic": {
        "label": "Clinic",
        "icon": "bi-hospital-fill",
        "desc": "Medical, dental & hospitals",
        "keywords": [
            "medical clinic",
            "multispeciality hospital",
            "dental clinic",
            "nursing home",
            "diagnostic center",
            "physiotherapy clinic",
        ],
    },
    "website": {
        "label": "Website",
        "icon": "bi-globe2",
        "desc": "Agencies, boutiques & showrooms",
        "keywords": [
            "travel agency",
            "real estate agency",
            "interior designer",
            "boutique shop",
            "event management company",
            "jewellery showroom",
        ],
    },
    "crm": {
        "label": "CRM",
        "icon": "bi-diagram-3-fill",
        "desc": "Builders, dealers & consultants",
        "keywords": [
            "real estate builder",
            "education consultancy",
            "immigration consultant",
            "car dealership",
            "solar company",
            "insurance agency",
        ],
    },
    "offset": {
        "label": "Offset / Print",
        "icon": "bi-printer-fill",
        "desc": "Offset press, binders & signage",
        "keywords": [
            "offset printing press",
            "book binding and printing",
            "flex printing and signage",
            "digital printing press",
            "invitation card printing",
        ],
    },
}

# OSM name pattern for study spaces that are not tagged amenity=library
OSM_NAME_REGEX = "self.?study|study.?(library|centre|center|point|hall|zone|room)|reading.?room|e-?library|digital library"
