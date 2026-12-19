"""MySQL helpers: stores scrapped leads directly in the CRM `enquiries` table."""
from contextlib import contextmanager
import json
import queue
import re
import threading
import pymysql
import pymysql.cursors

import config

_lock = threading.Lock()
_cols_cache = {}
_default_status_id = None
_status_map_cache = None
_pool = queue.LifoQueue(maxsize=5)

# Matches the web project's Lead Management (`enquiries`) table structure.
# Never runs ALTER TABLE on `enquiries` so connecting to the live web DB never modifies its schema.
SCHEMA = [
    """
    CREATE TABLE IF NOT EXISTS enquiries (
        id                BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        user_id           INT NULL DEFAULT 1,
        type              INT NULL DEFAULT 1,
        department_id     INT NULL DEFAULT 3,
        name              VARCHAR(255) NOT NULL,
        mobile            VARCHAR(50) NULL,
        mobile2           VARCHAR(50) NULL,
        email             VARCHAR(255) NULL,
        address           TEXT NULL,
        lead_from         VARCHAR(100) NULL,
        remark            TEXT NULL,
        message           TEXT NULL,
        enquiry_status_id INT NULL DEFAULT 0,
        reminder_date     DATETIME NULL,
        created_at        TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at        TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        deleted_at        TIMESTAMP NULL DEFAULT NULL,
        KEY idx_enq_mobile (mobile),
        KEY idx_enq_mobile2 (mobile2),
        KEY idx_enq_dept (department_id),
        KEY idx_enq_status (enquiry_status_id),
        KEY idx_enq_deleted (deleted_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS enquiry_histories (
        id                BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        user_id           INT NULL,
        enquiry_id        BIGINT UNSIGNED NOT NULL,
        type              INT NULL DEFAULT 1,
        department_id     INT NULL,
        name              VARCHAR(255) NULL,
        mobile            VARCHAR(50) NULL,
        mobile2           VARCHAR(50) NULL,
        email             VARCHAR(255) NULL,
        address           TEXT NULL,
        lead_from         VARCHAR(100) NULL,
        remark            TEXT NULL,
        message           TEXT NULL,
        enquiry_status_id INT NULL DEFAULT 0,
        reminder_date     DATETIME NULL,
        created_at        TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at        TIMESTAMP NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        deleted_at        TIMESTAMP NULL DEFAULT NULL,
        KEY idx_eh_enq (enquiry_id)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
    """,
    """
    CREATE TABLE IF NOT EXISTS enquiry_status (
        id         BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
        name       VARCHAR(255) NULL,
        color      VARCHAR(11) NULL,
        status     TINYINT(1) NULL DEFAULT 0,
        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
        deleted_at TIMESTAMP NULL DEFAULT NULL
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
        # Discard dead connections (2006 gone away / 2013 lost connection)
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
    global _default_status_id, _status_map_cache
    _cols_cache.clear()
    _default_status_id = None
    _status_map_cache = None
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                for stmt in SCHEMA:
                    cur.execute(stmt)
        get_default_enquiry_status_id()
        return
    except Exception:
        pass

    try:
        conn = connect(with_db=False)
        try:
            with conn.cursor() as cur:
                cur.execute(
                    f"CREATE DATABASE IF NOT EXISTS `{config.DB_NAME}` "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
        finally:
            conn.close()
    except Exception:
        pass

    with get_conn() as conn:
        with conn.cursor() as cur:
            for stmt in SCHEMA:
                cur.execute(stmt)
    get_default_enquiry_status_id()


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


def get_default_enquiry_status_id():
    """Resolve (or create) the 'New' status in `enquiry_status` and return its id."""
    global _default_status_id, _status_map_cache
    if _default_status_id is not None:
        return _default_status_id
    if config.CRM_ENQUIRY_STATUS_ID is not None:
        _default_status_id = config.CRM_ENQUIRY_STATUS_ID
        return _default_status_id

    target_name = config.CRM_ENQUIRY_STATUS_NAME
    try:
        with get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id, status, deleted_at FROM enquiry_status "
                    "WHERE LOWER(TRIM(name))=LOWER(%s) ORDER BY id ASC LIMIT 1",
                    (target_name,),
                )
                row = cur.fetchone()
                if row:
                    sid = int(row["id"])
                    if row.get("deleted_at") is not None or int(row.get("status") or 0) != 1:
                        cur.execute(
                            "UPDATE enquiry_status SET status=1, deleted_at=NULL WHERE id=%s",
                            (sid,),
                        )
                    _default_status_id = sid
                    _status_map_cache = None
                    return sid
                cur.execute(
                    "INSERT INTO enquiry_status (name, color, status) VALUES (%s, %s, 1)",
                    (target_name, "primary"),
                )
                _default_status_id = int(cur.lastrowid)
                _status_map_cache = None
                return _default_status_id
    except Exception:
        return 0


def get_status_map(refresh=False):
    """Return {id: {'name': ..., 'color': ...}} from `enquiry_status`."""
    global _status_map_cache
    if _status_map_cache is not None and not refresh:
        return _status_map_cache
    try:
        rows = query(
            "SELECT id, TRIM(name) AS name, color, status FROM enquiry_status "
            "WHERE deleted_at IS NULL ORDER BY id ASC"
        )
        _status_map_cache = {
            int(r["id"]): {
                "name": (r["name"] or "").strip() or f"Status {r['id']}",
                "color": (r["color"] or "primary").strip() or "primary",
                "active": int(r.get("status") or 0) == 1,
            }
            for r in rows
        }
        return _status_map_cache
    except Exception:
        return {}


def _clip(v, n):
    if isinstance(v, str) and len(v) > n:
        return v[:n]
    return v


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
    return _clip(s if s.startswith("+") else digits, 50)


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


def _format_remark(lead):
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
    if lead.get("maps_url"):
        parts.append(f"Map: {lead['maps_url']}")
    return " | ".join(parts) or None


def _format_message(lead):
    parts = []
    for label, key in (
        ("City", "city"),
        ("District", "district"),
        ("State", "state"),
        ("Country", "country"),
        ("Pincode", "postcode"),
        ("Source", "source"),
        ("SourceID", "source_id"),
    ):
        val = lead.get(key)
        if val not in (None, ""):
            parts.append(f"{label}: {val}")
    return " | ".join(parts) or None


def parse_enquiry_meta(row):
    """Extract structured display fields from an `enquiries` row for the scraper UI."""
    remark = row.get("remark") or ""
    message = row.get("message") or ""
    combined = f"{remark} | {message}"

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

    dept_id = row.get("department_id")
    dept_label = config.DEPARTMENT_LABELS.get(int(dept_id)) if dept_id is not None and str(dept_id).isdigit() else None

    return {
        "department_label": dept_label or "Custom",
        "business_type": _grab(r"\bType:\s*([^|]+)") or (dept_label.lower() if dept_label else None),
        "category": _grab(r"\bCategory:\s*([^|]+)"),
        "website": _grab(r"\bWebsite:\s*(https?://[^|\s]+|[^|\s]+)"),
        "maps_url": _grab(r"\bMap:\s*(https?://[^|\s]+)"),
        "whatsapp_status": wa_status,
        "whatsapp_number": wa_number,
        "rating": rating,
        "reviews": reviews,
        "city": _grab(r"\bCity:\s*([^|]+)"),
        "district": _grab(r"\bDistrict:\s*([^|]+)"),
        "state": _grab(r"\bState:\s*([^|]+)"),
        "country": _grab(r"\bCountry:\s*([^|]+)"),
        "postcode": _grab(r"\bPincode:\s*([^|]+)"),
        "source": _grab(r"\bSource:\s*([^|]+)"),
    }


def _like_escaped(val):
    return str(val).replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _phone_variants(num):
    """Return exact +91/91/0/10-digit variants for robust duplicate matching against CRM `enquiries`."""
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
    """Fast check in `enquiries` to skip already-stored leads before fetching full details."""
    if source_id:
        row = query(
            "SELECT id FROM enquiries WHERE deleted_at IS NULL AND message LIKE %s LIMIT 1",
            (f"%SourceID: {_like_escaped(source_id[:200])}%",),
            one=True,
        )
        if row:
            return True
    if firm_name and (district or state):
        if district and state:
            loc = _like_escaped(district[:120])
            st = _like_escaped(state[:120])
            row = query(
                "SELECT id FROM enquiries WHERE deleted_at IS NULL AND LOWER(name)=LOWER(%s) "
                "AND (address LIKE %s OR message LIKE %s) AND (address LIKE %s OR message LIKE %s) LIMIT 1",
                (firm_name[:255], f"%{loc}%", f"%{loc}%", f"%{st}%", f"%{st}%"),
                one=True,
            )
        else:
            loc = _like_escaped((district or state)[:120])
            row = query(
                "SELECT id FROM enquiries WHERE deleted_at IS NULL AND LOWER(name)=LOWER(%s) "
                "AND (address LIKE %s OR message LIKE %s) LIMIT 1",
                (firm_name[:255], f"%{loc}%", f"%{loc}%"),
                one=True,
            )
        if row:
            return True
    return False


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


def save_lead(lead):
    """Insert or merge one lead into `enquiries`. Returns 'inserted', 'updated' or 'skipped'."""
    name = _clip((lead.get("firm_name") or "").strip(), 255)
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

    email = _clip((lead.get("email") or "").strip() or None, 255)
    address = _format_address(lead)
    remark = _format_remark(lead)
    message = _format_message(lead)
    source = (lead.get("source") or "").strip()
    source_id = (lead.get("source_id") or "").strip()
    dept_id = config.resolve_department_id(lead.get("business_type"))
    lead_from = _clip(f"Lead Scrapping ({source})" if source else "Lead Scrapping", 100)
    default_status_id = get_default_enquiry_status_id()

    with _lock:
        with get_conn() as conn:
            with conn.cursor() as cur:
                existing = None

                if mobile or mobile2:
                    pvars = _phone_variants(mobile) + _phone_variants(mobile2)
                    pvars = list(dict.fromkeys(pvars))
                    if pvars:
                        ph = ", ".join(["%s"] * len(pvars))
                        cur.execute(
                            f"SELECT * FROM enquiries WHERE deleted_at IS NULL "
                            f"AND (mobile IN ({ph}) OR mobile2 IN ({ph})) ORDER BY id DESC LIMIT 1",
                            (*pvars, *pvars),
                        )
                        existing = cur.fetchone()
                    if not existing:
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
                                f"SELECT * FROM enquiries WHERE deleted_at IS NULL "
                                f"AND ({norm_m1} IN ({dph}) OR {norm_m2} IN ({dph})) ORDER BY id DESC LIMIT 1",
                                (*last10s, *last10s),
                            )
                            existing = cur.fetchone()

                if not existing and email:
                    cur.execute(
                        "SELECT * FROM enquiries WHERE deleted_at IS NULL "
                        "AND LOWER(email)=LOWER(%s) ORDER BY id DESC LIMIT 1",
                        (email,),
                    )
                    existing = cur.fetchone()

                if not existing and source_id:
                    cur.execute(
                        "SELECT * FROM enquiries WHERE deleted_at IS NULL "
                        "AND message LIKE %s ORDER BY id DESC LIMIT 1",
                        (f"%SourceID: {_like_escaped(source_id[:200])}%",),
                    )
                    existing = cur.fetchone()

                if not existing:
                    loc_val = lead.get("district") or lead.get("city")
                    st_val = lead.get("state")
                    if loc_val and st_val:
                        loc_pat = f"%{_like_escaped(str(loc_val)[:120])}%"
                        st_pat = f"%{_like_escaped(str(st_val)[:120])}%"
                        cur.execute(
                            "SELECT * FROM enquiries WHERE deleted_at IS NULL AND LOWER(name)=LOWER(%s) "
                            "AND (address LIKE %s OR message LIKE %s) "
                            "AND (address LIKE %s OR message LIKE %s) LIMIT 1",
                            (name, loc_pat, loc_pat, st_pat, st_pat),
                        )
                        existing = cur.fetchone()
                    elif loc_val or st_val:
                        one_pat = f"%{_like_escaped(str(loc_val or st_val)[:120])}%"
                        cur.execute(
                            "SELECT * FROM enquiries WHERE deleted_at IS NULL AND LOWER(name)=LOWER(%s) "
                            "AND (address LIKE %s OR message LIKE %s) LIMIT 1",
                            (name, one_pat, one_pat),
                        )
                        existing = cur.fetchone()

                if existing:
                    updates = {}
                    candidates = {
                        "mobile": mobile,
                        "mobile2": mobile2,
                        "email": email,
                        "address": address,
                        "remark": remark,
                        "message": message,
                    }
                    for k, new_val in candidates.items():
                        if new_val in (None, ""):
                            continue
                        if existing.get(k) in (None, ""):
                            updates[k] = new_val
                    if not updates:
                        return "skipped"
                    updates = _prepare_row_for_table(conn, "enquiries", updates)
                    if not updates:
                        return "skipped"
                    sets = ", ".join(f"`{k}`=%s" for k in updates)
                    meta = _get_table_meta(conn, "enquiries")
                    ts_clause = ", updated_at=NOW()" if "updated_at" in meta else ""
                    cur.execute(
                        f"UPDATE enquiries SET {sets}{ts_clause} WHERE id=%s",
                        (*updates.values(), existing["id"]),
                    )
                    return "updated"

                payload = {
                    "user_id": config.CRM_USER_ID,
                    "type": config.CRM_ENQUIRY_TYPE,
                    "department_id": dept_id,
                    "name": name,
                    "mobile": mobile,
                    "mobile2": mobile2,
                    "email": email,
                    "address": address,
                    "lead_from": lead_from,
                    "remark": remark,
                    "message": message,
                    "enquiry_status_id": default_status_id,
                }
                row_data = _prepare_row_for_table(conn, "enquiries", payload)
                cols = ", ".join(f"`{k}`" for k in row_data)
                ph = ", ".join(["%s"] * len(row_data))
                cur.execute(
                    f"INSERT INTO enquiries ({cols}) VALUES ({ph})",
                    list(row_data.values()),
                )
                enquiry_id = cur.lastrowid

                # Best-effort initial history entry (matches CRM convention)
                try:
                    hist_meta = _get_table_meta(conn, "enquiry_histories")
                    if hist_meta:
                        hist_payload = {
                            "user_id": config.CRM_USER_ID,
                            "enquiry_id": enquiry_id,
                            "type": config.CRM_ENQUIRY_TYPE,
                            "department_id": dept_id,
                            "name": name,
                            "mobile": mobile,
                            "mobile2": mobile2,
                            "email": email,
                            "address": address,
                            "lead_from": lead_from,
                            "remark": remark,
                            "message": message,
                            "enquiry_status_id": default_status_id,
                        }
                        hist_row = _prepare_row_for_table(conn, "enquiry_histories", hist_payload)
                        hcols = ", ".join(f"`{k}`" for k in hist_row)
                        hph = ", ".join(["%s"] * len(hist_row))
                        cur.execute(
                            f"INSERT INTO enquiry_histories ({hcols}) VALUES ({hph})",
                            list(hist_row.values()),
                        )
                except Exception:
                    pass

                return "inserted"


# ---------- small key/value cache (geocoding, admin area lists) ----------
def cache_get(key):
    row = query("SELECT payload FROM geo_cache WHERE cache_key=%s", (key[:255],), one=True)
    return json.loads(row["payload"]) if row else None


def cache_set(key, value):
    execute(
        "REPLACE INTO geo_cache (cache_key, payload) VALUES (%s, %s)",
        (key[:255], json.dumps(value)),
    )
