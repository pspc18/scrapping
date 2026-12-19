"""MySQL helpers: buffers scraped leads in local_store and syncs directly to CRM `pre_leads` table."""
from contextlib import contextmanager
from datetime import datetime
import json
import queue
import random
import re
import string
import threading
import pymysql
import pymysql.cursors

import config
import local_store

BATCH_SYNC_SIZE = config.BATCH_SYNC_SIZE

_lock = threading.Lock()
_sync_lock = threading.Lock()
_cols_cache = {}
_pool = queue.LifoQueue(maxsize=5)

# Matches the web project's Pre-Leads Hub (`pre_leads`) table structure.
# Never runs ALTER TABLE on `pre_leads` so connecting to the live web DB never modifies its schema.
SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS pre_leads (
        id                   BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        user_id              BIGINT UNSIGNED NULL,
        batch_id             VARCHAR(64) NOT NULL,
        batch_label          VARCHAR(255) NOT NULL,
        name                 VARCHAR(191) NULL,
        mobile               VARCHAR(30) NOT NULL,
        mobile2              VARCHAR(30) NULL,
        email                VARCHAR(191) NULL,
        city                 VARCHAR(191) NULL,
        address              TEXT NULL,
        source               VARCHAR(50) NULL DEFAULT 'chat_paste',
        raw_text             TEXT NULL,
        status               VARCHAR(30) NOT NULL DEFAULT 'pending',
        notes                TEXT NULL,
        is_converted         TINYINT(1) NOT NULL DEFAULT 0,
        converted_enquiry_id BIGINT UNSIGNED NULL,
        created_at           TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at           TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        deleted_at           TIMESTAMP NULL DEFAULT NULL,
        KEY idx_pl_batch (batch_id),
        KEY idx_pl_mobile (mobile),
        KEY idx_pl_status (status),
        KEY idx_pl_deleted (deleted_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS scrape_jobs (
        id          INT AUTO_INCREMENT PRIMARY KEY,
        params      TEXT,
        status      ENUM('queued','running','done','failed','stopped') NOT NULL DEFAULT 'queued',
        progress    INT NOT NULL DEFAULT 0,
        found       INT NOT NULL DEFAULT 0,
        inserted    INT NOT NULL DEFAULT 0,
        updated     INT NOT NULL DEFAULT 0,
        message     VARCHAR(500),
        log         MEDIUMTEXT,
        created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        finished_at TIMESTAMP NULL
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS geo_cache (
        cache_key  VARCHAR(255) PRIMARY KEY,
        payload    MEDIUMTEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
]


def connect(with_db=True):
    return pymysql.connect(
        host=config.DB_HOST, port=config.DB_PORT, user=config.DB_USER,
        password=config.DB_PASSWORD, database=config.DB_NAME if with_db else None,
        charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor, autocommit=True,
        connect_timeout=10,
    )


@contextmanager
def get_conn():
    """Borrow a reusable pooled MySQL connection (prevents hitting max_connections_per_hour)."""
    conn = None
    try:
        conn = _pool.get_nowait()
        try:
            conn.ping(reconnect=True)
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            conn = None
    except queue.Empty:
        conn = None

    if conn is None:
        conn = connect()

    broken = False
    try:
        yield conn
    except pymysql.err.OperationalError as e:
        if e.args and e.args[0] in (2006, 2013):
            broken = True
        raise
    finally:
        if broken:
            try:
                conn.close()
            except Exception:
                pass
        else:
            try:
                _pool.put_nowait(conn)
            except queue.Full:
                try:
                    conn.close()
                except Exception:
                    pass


def init_db():
    _cols_cache.clear()
    local_store.init_local_db()
    try:
        if local_store.count_pre_leads() == 0:
            pull_from_remote()
        else:
            reconcile_deleted_from_remote()
    except Exception as e:
        print(f"Warning: initial Pre-Leads sync skipped ({e})")


def reconcile_deleted_from_remote():
    """Fetch only active remote IDs (deleted_at IS NULL) and hide any locally cached rows deleted in CRM."""
    with _sync_lock:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM pre_leads WHERE deleted_at IS NULL")
                active_ids = [r["id"] for r in cur.fetchall()]
        return local_store.prune_deleted_remote_ids(active_ids)


def pull_from_remote():
    """Pull active pre_leads (deleted_at IS NULL) from remote MySQL into local_store in ONE query."""
    with _sync_lock:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM pre_leads WHERE deleted_at IS NULL ORDER BY id ASC")
                rows = cur.fetchall()
        local_store.bulk_import_remote_rows(rows)
        return len(rows)


def _get_table_meta(conn, table_name):
    if table_name in _cols_cache:
        return _cols_cache[table_name]
    try:
        with conn.cursor() as cur:
            cur.execute(f"SHOW COLUMNS FROM `{table_name}`")
            cols = {r["Field"]: r for r in cur.fetchall()}
            _cols_cache[table_name] = cols
            return cols
    except Exception:
        return {}


def query(sql, args=None, one=False):
    with get_conn() as conn:
        with conn.cursor() as cur:
            if args is None:
                cur.execute(sql)
            else:
                cur.execute(sql, args)
            rows = cur.fetchall()
            return (rows[0] if rows else None) if one else rows


def execute(sql, args=None):
    with get_conn() as conn:
        with conn.cursor() as cur:
            if args is None:
                cur.execute(sql)
            else:
                cur.execute(sql, args)
            return cur.lastrowid


def _clip(v, n):
    if isinstance(v, str) and len(v) > n:
        return v[:n]
    return v


def make_batch_info(business_type="library", target_label=""):
    """Generate PreLeadService-compatible batch_id and human-readable batch_label."""
    now = datetime.now()
    rand = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
    batch_id = f"BATCH-{now:%Y%m%d-%H%M%S}-{rand}"
    bt = (business_type or "library").strip().title()
    parts = ["Lead Scrapping", bt]
    if target_label:
        parts.append(target_label[:80])
    parts.append(now.strftime("%d %b %Y, %I:%M %p"))
    batch_label = _clip(" • ".join(parts), 255)
    return batch_id, batch_label


def to_crm_phone(raw):
    """Normalize phone into CRM format: 10-digit Indian mobile when +91, else cleaned E.164/digits."""
    if not raw:
        return None
    s = str(raw).strip()
    digits = re.sub(r"\D", "", s)
    if not digits:
        return None
    if len(digits) == 12 and digits.startswith("91"):
        return digits[2:]
    if len(digits) == 11 and digits.startswith("0"):
        return digits[1:]
    if len(digits) == 10:
        return digits
    return _clip(s if s.startswith("+") else digits, 30)


def _format_address(lead):
    addr = (lead.get("address") or "").strip()
    if addr:
        return addr
    parts = [lead.get("area"), lead.get("city"), lead.get("district"),
             lead.get("state"), lead.get("postcode"), lead.get("country")]
    clean = []
    for p in parts:
        p = (p or "").strip() if isinstance(p, str) else str(p or "").strip()
        if p and p not in clean:
            clean.append(p)
    return ", ".join(clean) or None


def _format_notes(lead):
    """Concise summary shown in Pre-Leads Hub CITY / NOTES column."""
    parts = []
    if lead.get("business_type"):
        parts.append(f"Type: {lead['business_type']}")
    if lead.get("category"):
        parts.append(f"Category: {lead['category']}")
    if lead.get("rating") is not None:
        rev = f" ({lead['reviews']})" if lead.get("reviews") is not None else ""
        parts.append(f"Rating: {lead['rating']}{rev}")
    wa_num = lead.get("whatsapp_number")
    wa_st = lead.get("whatsapp_status")
    if wa_num or (wa_st and wa_st != "none"):
        wa_val = f"{wa_st or 'none'}" + (f" ({wa_num})" if wa_num else "")
        parts.append(f"WA: {wa_val}")
    if lead.get("website"):
        parts.append(f"Website: {lead['website']}")
    return " | ".join(parts) or None


def _format_raw_text(lead, mobile, address):
    """Audit string matching existing `pre_leads.raw_text` format."""
    parts = []
    if lead.get("firm_name"):
        parts.append(f"Business / Lead Name: {lead['firm_name']}")
    if mobile:
        parts.append(f"Phone Number: {mobile}")
    if address:
        parts.append(f"Address & Details: {address}")
    for label, key in (
        ("City", "city"),
        ("District", "district"),
        ("State", "state"),
        ("Country", "country"),
        ("Pincode", "postcode"),
        ("Website", "website"),
        ("Map", "maps_url"),
        ("Source", "source"),
        ("SourceID", "source_id"),
    ):
        val = lead.get(key)
        if val not in (None, ""):
            parts.append(f"{label}: {val}")
    return " | ".join(parts) or None


def parse_pre_lead_meta(row):
    """Extract structured display fields from a `pre_leads` row for the scraper UI."""
    notes = row.get("notes") or ""
    raw_text = row.get("raw_text") or ""
    combined = f"{notes} | {raw_text}"

    def _grab(pattern):
        m = re.search(pattern, combined)
        return m.group(1).strip() if m else None

    wa_raw = _grab(r"\bWA:\s*([^|]+)")
    wa_status = "none"
    wa_number = None
    if wa_raw:
        wm = re.match(r"(verified|probable|none)\s*(?:\(([^)]+)\))?", wa_raw, re.I)
        if wm:
            wa_status = wm.group(1).lower()
            wa_number = wm.group(2).strip() if wm.group(2) else None

    if not wa_number and row.get("mobile"):
        m1 = str(row["mobile"])
        if len(re.sub(r"\D", "", m1)) >= 10:
            wa_number = m1
            if wa_status == "none":
                wa_status = "probable"

    rating = None
    reviews = None
    rat_raw = _grab(r"\bRating:\s*([^|]+)")
    if rat_raw:
        rm = re.match(r"([0-9.]+)\s*(?:\((\d+)\))?", rat_raw)
        if rm:
            rating = rm.group(1)
            reviews = rm.group(2)

    return {
        "business_type": _grab(r"\bType:\s*([^|]+)"),
        "category": _grab(r"\bCategory:\s*([^|]+)"),
        "website": _grab(r"\bWebsite:\s*(https?://[^|\s]+|[^|\s]+)"),
        "maps_url": _grab(r"\bMap:\s*(https?://[^|\s]+)"),
        "whatsapp_status": wa_status,
        "whatsapp_number": wa_number,
        "rating": rating,
        "reviews": reviews,
        "district": _grab(r"\bDistrict:\s*([^|]+)"),
        "state": _grab(r"\bState:\s*([^|]+)"),
        "country": _grab(r"\bCountry:\s*([^|]+)"),
        "postcode": _grab(r"\bPincode:\s*([^|]+)"),
    }


def _like_escaped(val):
    return str(val).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _phone_variants(num):
    """Return exact +91/91/0/10-digit variants for duplicate matching against CRM tables."""
    if not num:
        return []
    s = str(num).strip()
    digits = re.sub(r"\D", "", s)
    variants = [s]
    if len(digits) >= 10:
        d10 = digits[-10:]
        variants.extend([d10, f"+91{d10}", f"91{d10}", f"0{d10}"])
    return list(dict.fromkeys(v for v in variants if v))


def lead_exists(source, source_id, firm_name=None, state=None, district=None):
    """Fast local check in persistent storage (zero remote DB hits)."""
    return local_store.lead_exists(source, source_id, firm_name=firm_name, state=state, district=district)


def _prepare_row_for_table(conn, table_name, payload):
    """Filter payload to columns that actually exist in `table_name` and satisfy NOT NULL columns."""
    meta = _get_table_meta(conn, table_name)
    if not meta:
        return payload
    clean = {}
    for k, v in payload.items():
        if k not in meta:
            continue
        col = meta[k]
        if v is None and col.get("Null") == "NO" and col.get("Default") is None:
            t = (col.get("Type") or "").lower()
            v = 0 if any(x in t for x in ("int", "decimal", "float", "double")) else ""
        clean[k] = v
    return clean


def _find_by_mobile(cur, table_name, mobile, mobile2):
    pvars = list(dict.fromkeys(_phone_variants(mobile) + _phone_variants(mobile2)))
    if pvars:
        ph = ", ".join(["%s"] * len(pvars))
        cur.execute(
            f"SELECT * FROM `{table_name}` WHERE deleted_at IS NULL "
            f"AND (mobile IN ({ph}) OR mobile2 IN ({ph})) ORDER BY id DESC LIMIT 1",
            (*pvars, *pvars),
        )
        row = cur.fetchone()
        if row:
            return row
    last10s = list(dict.fromkeys(
        re.sub(r"\D", "", v)[-10:]
        for v in (mobile, mobile2)
        if v and len(re.sub(r"\D", "", v)) >= 10
    ))
    if last10s:
        dph = ", ".join(["%s"] * len(last10s))
        norm_m1 = "RIGHT(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(mobile,''),' ',''),'-',''),'+',''),'.',''), 10)"
        norm_m2 = "RIGHT(REPLACE(REPLACE(REPLACE(REPLACE(COALESCE(mobile2,''),' ',''),'-',''),'+',''),'.',''), 10)"
        cur.execute(
            f"SELECT * FROM `{table_name}` WHERE deleted_at IS NULL "
            f"AND ({norm_m1} IN ({dph}) OR {norm_m2} IN ({dph})) ORDER BY id DESC LIMIT 1",
            (*last10s, *last10s),
        )
        return cur.fetchone()
    return None


def _push_row_to_remote(conn, cur, row):
    """Sync a single local_store row to remote MySQL `pre_leads` using an existing connection."""
    sync_op = row.get("sync_op") or "upsert"
    remote_id = row.get("remote_id")

    if sync_op == "delete" and remote_id:
        cur.execute("UPDATE pre_leads SET deleted_at=NOW(), updated_at=NOW() WHERE id=%s", (remote_id,))
        return remote_id

    if sync_op == "update" and remote_id:
        upd = {}
        for k in ("name", "mobile", "mobile2", "email", "city", "address", "source", "raw_text", "status", "notes"):
            if k in row:
                upd[k] = row[k]
        upd = _prepare_row_for_table(conn, "pre_leads", upd)
        if upd:
            sets = ", ".join(f"`{k}`=%s" for k in upd)
            meta = _get_table_meta(conn, "pre_leads")
            ts_clause = ", updated_at=NOW()" if "updated_at" in meta else ""
            cur.execute(
                f"UPDATE pre_leads SET {sets}{ts_clause} WHERE id=%s AND deleted_at IS NULL",
                (*upd.values(), remote_id),
            )
        return remote_id

    mobile = (row.get("mobile") or "").strip()
    if not mobile:
        return remote_id

    name = _clip((row.get("name") or "").strip(), 191) or None
    mobile2 = _clip((row.get("mobile2") or "").strip() or None, 30)
    email = _clip((row.get("email") or "").strip() or None, 191)
    source_id = (row.get("source_id_key") or "").strip()

    # If lead is already in official CRM `enquiries`, do not duplicate it in `pre_leads`
    if _find_by_mobile(cur, "enquiries", mobile, mobile2):
        return remote_id

    existing = None
    if remote_id:
        cur.execute("SELECT * FROM pre_leads WHERE id=%s AND deleted_at IS NULL LIMIT 1", (remote_id,))
        existing = cur.fetchone()

    if not existing:
        existing = _find_by_mobile(cur, "pre_leads", mobile, mobile2)

    if not existing and email:
        cur.execute(
            "SELECT * FROM pre_leads WHERE deleted_at IS NULL AND LOWER(email)=LOWER(%s) ORDER BY id DESC LIMIT 1",
            (email,),
        )
        existing = cur.fetchone()

    if not existing and source_id:
        cur.execute(
            "SELECT * FROM pre_leads WHERE deleted_at IS NULL AND raw_text LIKE %s ORDER BY id DESC LIMIT 1",
            (f"%SourceID: {_like_escaped(source_id[:200])}%",),
        )
        existing = cur.fetchone()

    if existing:
        updates = {}
        for k in ("name", "mobile2", "email", "city", "address", "notes", "raw_text"):
            new_val = row.get(k)
            if new_val not in (None, "") and existing.get(k) in (None, ""):
                updates[k] = new_val
        updates = _prepare_row_for_table(conn, "pre_leads", updates)
        if updates:
            sets = ", ".join(f"`{k}`=%s" for k in updates)
            meta = _get_table_meta(conn, "pre_leads")
            ts_clause = ", updated_at=NOW()" if "updated_at" in meta else ""
            cur.execute(
                f"UPDATE pre_leads SET {sets}{ts_clause} WHERE id=%s",
                (*updates.values(), existing["id"]),
            )
        return existing["id"]

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    payload = {
        "user_id": row.get("user_id") or config.CRM_USER_ID,
        "batch_id": _clip(row.get("batch_id") or make_batch_info()[0], 64),
        "batch_label": _clip(row.get("batch_label") or make_batch_info()[1], 255),
        "name": name,
        "mobile": _clip(mobile, 30),
        "mobile2": mobile2,
        "email": email,
        "city": _clip(row.get("city"), 191),
        "address": row.get("address"),
        "source": _clip(row.get("source") or "gmaps_free", 50),
        "raw_text": row.get("raw_text"),
        "status": _clip(row.get("status") or "pending", 30),
        "notes": row.get("notes"),
        "is_converted": int(bool(row.get("is_converted"))),
        "converted_enquiry_id": row.get("converted_enquiry_id"),
        "created_at": now_str,
        "updated_at": now_str,
    }
    row_data = _prepare_row_for_table(conn, "pre_leads", payload)
    cols = ", ".join(f"`{k}`" for k in row_data)
    ph = ", ".join(["%s"] * len(row_data))
    cur.execute(f"INSERT INTO pre_leads ({cols}) VALUES ({ph})", list(row_data.values()))
    return cur.lastrowid


def flush_pending_to_remote(batch_size=BATCH_SYNC_SIZE, flush_all=False):
    """Push pending pre_leads from local_store to remote MySQL in batches of 100."""
    synced_total = 0
    with _sync_lock:
        while True:
            pending = local_store.count_pending_sync()
            if pending == 0:
                break
            if not flush_all and pending < batch_size:
                break
            batch = local_store.get_pending_batch(limit=batch_size)
            if not batch:
                break
            updates = []
            try:
                with get_conn() as conn:
                    with conn.cursor() as cur:
                        for row in batch:
                            rid = _push_row_to_remote(conn, cur, row)
                            updates.append((row["local_id"], rid))
                local_store.mark_synced(updates)
                synced_total += len(updates)
            except Exception as e:
                print(f"Batch sync deferred ({len(batch)} leads kept safely in local_store): {e}")
                return {"synced": synced_total, "pending": local_store.count_pending_sync(), "error": str(e)}
            if not flush_all:
                break
    return {"synced": synced_total, "pending": local_store.count_pending_sync(), "error": None}


def save_lead(lead, batch_id=None, batch_label=None):
    """Save lead to persistent local_store (`pre_leads`) immediately, and sync to remote MySQL in batches of 100."""
    name = _clip((lead.get("firm_name") or "").strip(), 191)
    if not name:
        return "skipped"

    primary_raw = lead.get("phone_e164") or lead.get("whatsapp_number") or lead.get("phone")
    mobile = to_crm_phone(primary_raw)
    wa_crm = to_crm_phone(lead.get("whatsapp_number"))
    mobile2 = wa_crm if (wa_crm and wa_crm != mobile) else None

    if not mobile2 and lead.get("phone"):
        alt = to_crm_phone(lead.get("phone"))
        if alt and alt != mobile:
            mobile2 = alt

    email = _clip((lead.get("email") or "").strip() or None, 191)
    city = _clip((lead.get("city") or lead.get("district") or "").strip() or None, 191)
    address = _format_address(lead)
    notes = _format_notes(lead)
    raw_text = _format_raw_text(lead, mobile, address)
    source = _clip((lead.get("source") or "gmaps_free").strip(), 50)

    if not batch_id or not batch_label:
        def_id, def_lbl = make_batch_info(lead.get("business_type"), city or lead.get("state") or "")
        batch_id = batch_id or def_id
        batch_label = batch_label or def_lbl

    payload = {
        "user_id": config.CRM_USER_ID,
        "batch_id": _clip(batch_id, 64),
        "batch_label": _clip(batch_label, 255),
        "name": name,
        "mobile": _clip(mobile or "", 30),
        "mobile2": _clip(mobile2, 30) if mobile2 else None,
        "email": email,
        "city": city,
        "address": address,
        "source": source,
        "raw_text": raw_text,
        "status": "pending",
        "notes": notes,
    }

    with _lock:
        result, pending_count = local_store.upsert_lead_local(payload, lead)
        if pending_count >= BATCH_SYNC_SIZE:
            flush_pending_to_remote(batch_size=BATCH_SYNC_SIZE, flush_all=False)
        return result


# ---------- small key/value cache (geocoding, admin area lists) ----------
def cache_get(key):
    return local_store.cache_get(key)


def cache_set(key, value):
    local_store.cache_set(key, value)
