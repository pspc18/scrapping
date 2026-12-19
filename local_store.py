"""Persistent local SQLite storage (WAL mode) for zero-loss `pre_leads` buffering,
fast local reads (no repeated remote DB hits), job checkpoints, and geo cache.
"""
from contextlib import contextmanager
import json
import os
import re
import sqlite3
import threading

import config

DATA_DIR = os.path.join(config.BASE_DIR, "data")
DB_PATH = os.path.join(DATA_DIR, "local_store.db")

_lock = threading.RLock()


def _last10(raw):
    if not raw:
        return None
    d = re.sub(r"\D", "", str(raw))
    return d[-10:] if len(d) >= 10 else None


def _extract_source_id(raw_text):
    if not raw_text:
        return None
    m = re.search(r"\bSourceID:\s*([^|]+)", str(raw_text))
    return m.group(1).strip()[:255] if m else None


@contextmanager
def get_conn():
    os.makedirs(DATA_DIR, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA temp_store=MEMORY")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_local_db():
    with _lock:
        with get_conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS pre_leads (
                    local_id              INTEGER PRIMARY KEY AUTOINCREMENT,
                    remote_id             INTEGER UNIQUE,
                    user_id               INTEGER DEFAULT 1,
                    batch_id              TEXT NOT NULL,
                    batch_label           TEXT NOT NULL,
                    name                  TEXT,
                    mobile                TEXT NOT NULL,
                    mobile2               TEXT,
                    email                 TEXT,
                    city                  TEXT,
                    address               TEXT,
                    source                TEXT DEFAULT 'gmaps_free',
                    raw_text              TEXT,
                    status                TEXT NOT NULL DEFAULT 'pending',
                    notes                 TEXT,
                    is_converted          INTEGER NOT NULL DEFAULT 0,
                    converted_enquiry_id  INTEGER,
                    created_at            TEXT DEFAULT (datetime('now','localtime')),
                    updated_at            TEXT DEFAULT (datetime('now','localtime')),
                    deleted_at            TEXT,
                    sync_pending          INTEGER NOT NULL DEFAULT 0,
                    sync_op               TEXT NOT NULL DEFAULT 'upsert',
                    source_id_key         TEXT,
                    mobile_last10         TEXT,
                    mobile2_last10        TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_loc_pl_deleted ON pre_leads(deleted_at);
                CREATE INDEX IF NOT EXISTS idx_loc_pl_pending ON pre_leads(sync_pending, local_id);
                CREATE INDEX IF NOT EXISTS idx_loc_pl_batch ON pre_leads(batch_id);
                CREATE INDEX IF NOT EXISTS idx_loc_pl_m1 ON pre_leads(mobile_last10);
                CREATE INDEX IF NOT EXISTS idx_loc_pl_m2 ON pre_leads(mobile2_last10);
                CREATE INDEX IF NOT EXISTS idx_loc_pl_email ON pre_leads(LOWER(email));
                CREATE INDEX IF NOT EXISTS idx_loc_pl_srcid ON pre_leads(source_id_key);
                CREATE INDEX IF NOT EXISTS idx_loc_pl_status ON pre_leads(status);

                CREATE TABLE IF NOT EXISTS scrape_jobs (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    params      TEXT,
                    batch_id    TEXT,
                    batch_label TEXT,
                    status      TEXT NOT NULL DEFAULT 'queued',
                    progress    INTEGER NOT NULL DEFAULT 0,
                    found       INTEGER NOT NULL DEFAULT 0,
                    inserted    INTEGER NOT NULL DEFAULT 0,
                    updated     INTEGER NOT NULL DEFAULT 0,
                    message     TEXT,
                    log         TEXT,
                    checkpoint  TEXT,
                    created_at  TEXT DEFAULT (datetime('now','localtime')),
                    finished_at TEXT
                );

                CREATE TABLE IF NOT EXISTS geo_cache (
                    cache_key  TEXT PRIMARY KEY,
                    payload    TEXT,
                    created_at TEXT DEFAULT (datetime('now','localtime'))
                );

                CREATE TABLE IF NOT EXISTS meta (
                    key   TEXT PRIMARY KEY,
                    value TEXT
                );
                """
            )
            # Migrate scrape_jobs if upgrading an existing local_store.db
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(scrape_jobs)").fetchall()}
            for col in ("batch_id", "batch_label", "checkpoint"):
                if col not in cols:
                    conn.execute(f"ALTER TABLE scrape_jobs ADD COLUMN {col} TEXT")


def _dict_rows(rows):
    return [dict(r) for r in rows]


def count_pre_leads():
    with _lock:
        with get_conn() as conn:
            r = conn.execute("SELECT COUNT(*) AS c FROM pre_leads WHERE deleted_at IS NULL").fetchone()
            return int(r["c"]) if r else 0


def count_pending_sync():
    with _lock:
        with get_conn() as conn:
            r = conn.execute("SELECT COUNT(*) AS c FROM pre_leads WHERE sync_pending=1").fetchone()
            return int(r["c"]) if r else 0


def get_pending_batch(limit=100):
    with _lock:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM pre_leads WHERE sync_pending=1 ORDER BY local_id ASC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return _dict_rows(rows)


def mark_synced(updates):
    """updates: list of (local_id, remote_id_or_None)"""
    if not updates:
        return
    with _lock:
        with get_conn() as conn:
            for local_id, remote_id in updates:
                if remote_id is not None:
                    dup = conn.execute(
                        "SELECT local_id FROM pre_leads WHERE remote_id=? AND local_id<>?",
                        (remote_id, local_id),
                    ).fetchone()
                    if dup:
                        conn.execute(
                            "UPDATE pre_leads SET sync_pending=0 WHERE local_id=?",
                            (local_id,),
                        )
                    else:
                        conn.execute(
                            "UPDATE pre_leads SET remote_id=?, sync_pending=0 WHERE local_id=?",
                            (remote_id, local_id),
                        )
                else:
                    conn.execute(
                        "UPDATE pre_leads SET sync_pending=0 WHERE local_id=?",
                        (local_id,),
                    )


def prune_deleted_remote_ids(active_ids, conn=None):
    """Soft-delete local rows whose remote_id is no longer active (deleted_at IS NOT NULL or removed) in MySQL."""
    ids = [(int(x),) for x in active_ids if x is not None]

    def _prune(c):
        c.execute("CREATE TEMP TABLE IF NOT EXISTS _active_remote_ids (id INTEGER PRIMARY KEY)")
        c.execute("DELETE FROM _active_remote_ids")
        if ids:
            c.executemany("INSERT OR IGNORE INTO _active_remote_ids (id) VALUES (?)", ids)
        cur = c.execute(
            "UPDATE pre_leads SET deleted_at=datetime('now','localtime'), updated_at=datetime('now','localtime') "
            "WHERE remote_id IS NOT NULL AND sync_pending=0 AND deleted_at IS NULL "
            "AND remote_id NOT IN (SELECT id FROM _active_remote_ids)"
        )
        return cur.rowcount

    if conn is not None:
        return _prune(conn)
    with _lock:
        with get_conn() as c:
            return _prune(c)


def bulk_import_remote_rows(rows):
    """Populate/refresh local_store from active remote MySQL `pre_leads` rows without overwriting unsynced local rows."""
    with _lock:
        with get_conn() as conn:
            active_ids = []
            for r in rows:
                rid = r.get("id")
                if rid is None or r.get("deleted_at") is not None:
                    continue
                active_ids.append(rid)
                existing = conn.execute(
                    "SELECT local_id, sync_pending FROM pre_leads WHERE remote_id=?",
                    (rid,),
                ).fetchone()
                m1 = r.get("mobile") or ""
                m2 = r.get("mobile2")
                raw_txt = r.get("raw_text")
                created = str(r["created_at"]) if r.get("created_at") else None
                updated = str(r["updated_at"]) if r.get("updated_at") else None
                deleted = str(r["deleted_at"]) if r.get("deleted_at") else None
                if existing:
                    if existing["sync_pending"] == 1:
                        continue
                    conn.execute(
                        """UPDATE pre_leads SET
                            user_id=?, batch_id=?, batch_label=?, name=?, mobile=?, mobile2=?,
                            email=?, city=?, address=?, source=?, raw_text=?, status=?, notes=?,
                            is_converted=?, converted_enquiry_id=?, created_at=?, updated_at=?, deleted_at=?,
                            source_id_key=?, mobile_last10=?, mobile2_last10=?
                           WHERE local_id=?""",
                        (
                            r.get("user_id"), r.get("batch_id") or "", r.get("batch_label") or "",
                            r.get("name"), m1, m2, r.get("email"), r.get("city"),
                            r.get("address"), r.get("source"), raw_txt,
                            r.get("status") or "pending", r.get("notes"),
                            int(bool(r.get("is_converted"))), r.get("converted_enquiry_id"),
                            created, updated, deleted,
                            _extract_source_id(raw_txt), _last10(m1), _last10(m2),
                            existing["local_id"],
                        ),
                    )
                else:
                    conn.execute(
                        """INSERT INTO pre_leads (
                            remote_id, user_id, batch_id, batch_label, name, mobile, mobile2,
                            email, city, address, source, raw_text, status, notes,
                            is_converted, converted_enquiry_id, created_at, updated_at, deleted_at,
                            sync_pending, sync_op, source_id_key, mobile_last10, mobile2_last10
                        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,'upsert',?,?,?)""",
                        (
                            rid, r.get("user_id"), r.get("batch_id") or "", r.get("batch_label") or "",
                            r.get("name"), m1, m2, r.get("email"), r.get("city"),
                            r.get("address"), r.get("source"), raw_txt,
                            r.get("status") or "pending", r.get("notes"),
                            int(bool(r.get("is_converted"))), r.get("converted_enquiry_id"),
                            created, updated, deleted,
                            _extract_source_id(raw_txt), _last10(m1), _last10(m2),
                        ),
                    )
            prune_deleted_remote_ids(active_ids, conn=conn)
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_pre_leads_pull_at', datetime('now','localtime'))"
            )


def lead_exists(source, source_id, firm_name=None, state=None, district=None):
    with _lock:
        with get_conn() as conn:
            if source_id:
                sid = str(source_id)[:255]
                row = conn.execute(
                    "SELECT local_id FROM pre_leads WHERE deleted_at IS NULL AND source_id_key=? LIMIT 1",
                    (sid,),
                ).fetchone()
                if row:
                    return True
            if firm_name and (district or state):
                if district and state:
                    row = conn.execute(
                        "SELECT local_id FROM pre_leads WHERE deleted_at IS NULL AND LOWER(name)=LOWER(?) "
                        "AND (city LIKE ? OR address LIKE ? OR raw_text LIKE ?) "
                        "AND (address LIKE ? OR raw_text LIKE ?) LIMIT 1",
                        (firm_name[:191], f"%{district[:120]}%", f"%{district[:120]}%", f"%{district[:120]}%",
                         f"%{state[:120]}%", f"%{state[:120]}%"),
                    ).fetchone()
                else:
                    loc = str(district or state)[:120]
                    row = conn.execute(
                        "SELECT local_id FROM pre_leads WHERE deleted_at IS NULL AND LOWER(name)=LOWER(?) "
                        "AND (city LIKE ? OR address LIKE ? OR raw_text LIKE ?) LIMIT 1",
                        (firm_name[:191], f"%{loc}%", f"%{loc}%", f"%{loc}%"),
                    ).fetchone()
                if row:
                    return True
            return False


def _find_existing_local(conn, mobile, mobile2, email, source_id, name, loc_val, st_val):
    last10s = list(dict.fromkeys(x for x in (_last10(mobile), _last10(mobile2)) if x))
    if last10s:
        ph = ",".join("?" * len(last10s))
        row = conn.execute(
            f"SELECT * FROM pre_leads WHERE deleted_at IS NULL "
            f"AND (mobile_last10 IN ({ph}) OR mobile2_last10 IN ({ph})) ORDER BY local_id DESC LIMIT 1",
            (*last10s, *last10s),
        ).fetchone()
        if row:
            return dict(row)

    if email:
        row = conn.execute(
            "SELECT * FROM pre_leads WHERE deleted_at IS NULL AND LOWER(email)=LOWER(?) ORDER BY local_id DESC LIMIT 1",
            (email,),
        ).fetchone()
        if row:
            return dict(row)

    if source_id:
        row = conn.execute(
            "SELECT * FROM pre_leads WHERE deleted_at IS NULL AND source_id_key=? ORDER BY local_id DESC LIMIT 1",
            (source_id[:255],),
        ).fetchone()
        if row:
            return dict(row)

    if loc_val and st_val:
        lp = f"%{str(loc_val)[:120]}%"
        sp = f"%{str(st_val)[:120]}%"
        row = conn.execute(
            "SELECT * FROM pre_leads WHERE deleted_at IS NULL AND LOWER(name)=LOWER(?) "
            "AND (city LIKE ? OR address LIKE ? OR raw_text LIKE ?) "
            "AND (address LIKE ? OR raw_text LIKE ?) LIMIT 1",
            (name, lp, lp, lp, sp, sp),
        ).fetchone()
        if row:
            return dict(row)
    elif loc_val or st_val:
        op = f"%{str(loc_val or st_val)[:120]}%"
        row = conn.execute(
            "SELECT * FROM pre_leads WHERE deleted_at IS NULL AND LOWER(name)=LOWER(?) "
            "AND (city LIKE ? OR address LIKE ? OR raw_text LIKE ?) LIMIT 1",
            (name, op, op, op),
        ).fetchone()
        if row:
            return dict(row)

    return None


def upsert_lead_local(payload, lead_meta):
    """Save or merge one scraped lead into local_store.db (`pre_leads`) with sync_pending=1 when mobile exists.
    Returns ('inserted'|'updated'|'skipped', pending_count).
    """
    name = payload["name"]
    mobile = payload.get("mobile") or ""
    mobile2 = payload.get("mobile2")
    email = payload.get("email")
    source_id = (lead_meta.get("source_id") or "").strip()
    loc_val = lead_meta.get("district") or lead_meta.get("city")
    st_val = lead_meta.get("state")

    # Only sync leads with a valid mobile into CRM `pre_leads` (mobile is NOT NULL & used by Pre-Leads Hub)
    should_sync = 1 if mobile else 0

    with _lock:
        with get_conn() as conn:
            existing = _find_existing_local(conn, mobile, mobile2, email, source_id, name, loc_val, st_val)
            if existing:
                updates = {}
                for k in ("mobile", "mobile2", "email", "city", "address", "notes", "raw_text"):
                    new_val = payload.get(k)
                    if new_val not in (None, "") and existing.get(k) in (None, ""):
                        updates[k] = new_val
                if not updates:
                    cnt = conn.execute("SELECT COUNT(*) AS c FROM pre_leads WHERE sync_pending=1").fetchone()["c"]
                    return "skipped", int(cnt)
                if "mobile" in updates:
                    updates["mobile_last10"] = _last10(updates["mobile"])
                if "mobile2" in updates:
                    updates["mobile2_last10"] = _last10(updates["mobile2"])
                if "raw_text" in updates:
                    updates["source_id_key"] = _extract_source_id(updates["raw_text"])
                effective_mobile = updates.get("mobile") or existing.get("mobile")
                if effective_mobile:
                    updates["sync_pending"] = 1
                    if existing.get("remote_id"):
                        updates["sync_op"] = "update"
                sets = ", ".join(f"{k}=?" for k in updates)
                conn.execute(
                    f"UPDATE pre_leads SET {sets}, updated_at=datetime('now','localtime') WHERE local_id=?",
                    (*updates.values(), existing["local_id"]),
                )
                cnt = conn.execute("SELECT COUNT(*) AS c FROM pre_leads WHERE sync_pending=1").fetchone()["c"]
                return "updated", int(cnt)

            conn.execute(
                """INSERT INTO pre_leads (
                    user_id, batch_id, batch_label, name, mobile, mobile2, email,
                    city, address, source, raw_text, status, notes, is_converted,
                    sync_pending, sync_op, source_id_key, mobile_last10, mobile2_last10
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,?,'upsert',?,?,?)""",
                (
                    payload["user_id"], payload["batch_id"], payload["batch_label"], name,
                    mobile, mobile2, email, payload.get("city"), payload.get("address"),
                    payload.get("source"), payload.get("raw_text"),
                    payload.get("status") or "pending", payload.get("notes"),
                    should_sync,
                    source_id[:255] if source_id else _extract_source_id(payload.get("raw_text")),
                    _last10(mobile), _last10(mobile2),
                ),
            )
            cnt = conn.execute("SELECT COUNT(*) AS c FROM pre_leads WHERE sync_pending=1").fetchone()["c"]
            return "inserted", int(cnt)


def query_local_pre_leads(where_sql, params, order_sql="local_id DESC", limit=None, offset=None):
    with _lock:
        with get_conn() as conn:
            sql = f"SELECT local_id AS id, * FROM pre_leads {where_sql} ORDER BY {order_sql}"
            qparams = list(params)
            if limit is not None:
                sql += " LIMIT ? OFFSET ?"
                qparams.extend([int(limit), int(offset or 0)])
            return _dict_rows(conn.execute(sql, qparams).fetchall())


def count_local_pre_leads(where_sql, params):
    with _lock:
        with get_conn() as conn:
            r = conn.execute(f"SELECT COUNT(*) AS c FROM pre_leads {where_sql}", params).fetchone()
            return int(r["c"]) if r else 0


def stats_local_pre_leads(where_sql, params):
    with _lock:
        with get_conn() as conn:
            r = conn.execute(
                f"""SELECT COUNT(*) AS total,
                    SUM(CASE WHEN COALESCE(notes,'') LIKE '%WA: verified%' OR COALESCE(raw_text,'') LIKE '%WA: verified%' THEN 1 ELSE 0 END) AS wa_verified,
                    SUM(CASE WHEN COALESCE(notes,'') LIKE '%WA: probable%' OR (COALESCE(notes,'') NOT LIKE '%WA: verified%' AND mobile IS NOT NULL AND mobile<>'') THEN 1 ELSE 0 END) AS wa_probable,
                    SUM(CASE WHEN (mobile IS NOT NULL AND mobile<>'') OR (mobile2 IS NOT NULL AND mobile2<>'') THEN 1 ELSE 0 END) AS with_phone,
                    SUM(CASE WHEN email IS NOT NULL AND email<>'' THEN 1 ELSE 0 END) AS with_email,
                    COUNT(DISTINCT CASE WHEN batch_id<>'' THEN batch_id END) AS batches,
                    SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END) AS pending_calls
                    FROM pre_leads {where_sql}""",
                params,
            ).fetchone()
            return {k: int(r[k] or 0) for k in r.keys()}


def filters_local_pre_leads():
    with _lock:
        with get_conn() as conn:
            batches = conn.execute(
                "SELECT batch_id, MAX(batch_label) AS batch_label, COUNT(*) AS cnt "
                "FROM pre_leads WHERE deleted_at IS NULL AND batch_id IS NOT NULL AND batch_id<>'' "
                "GROUP BY batch_id ORDER BY MAX(local_id) DESC"
            ).fetchall()
            sources = conn.execute(
                "SELECT DISTINCT source FROM pre_leads WHERE deleted_at IS NULL AND source IS NOT NULL AND source<>'' ORDER BY source"
            ).fetchall()
            statuses = conn.execute(
                "SELECT DISTINCT status FROM pre_leads WHERE deleted_at IS NULL AND status IS NOT NULL AND status<>'' ORDER BY status"
            ).fetchall()
            return _dict_rows(batches), _dict_rows(sources), _dict_rows(statuses)


def update_local_pre_lead(local_id, allowed):
    with _lock:
        with get_conn() as conn:
            row = conn.execute("SELECT remote_id, mobile FROM pre_leads WHERE local_id=? AND deleted_at IS NULL", (local_id,)).fetchone()
            if not row:
                return False
            fields = dict(allowed)
            if "mobile" in fields:
                fields["mobile"] = fields["mobile"] or ""
                fields["mobile_last10"] = _last10(fields["mobile"])
            if "mobile2" in fields:
                fields["mobile2_last10"] = _last10(fields["mobile2"])
            if "raw_text" in fields:
                fields["source_id_key"] = _extract_source_id(fields["raw_text"])
            effective_mobile = fields.get("mobile") if "mobile" in fields else row["mobile"]
            if effective_mobile:
                fields["sync_pending"] = 1
                fields["sync_op"] = "update" if row["remote_id"] else "upsert"
            sets = ", ".join(f"{k}=?" for k in fields)
            conn.execute(
                f"UPDATE pre_leads SET {sets}, updated_at=datetime('now','localtime') WHERE local_id=?",
                (*fields.values(), local_id),
            )
            return True


def delete_local_pre_lead(local_id):
    with _lock:
        with get_conn() as conn:
            row = conn.execute("SELECT remote_id FROM pre_leads WHERE local_id=?", (local_id,)).fetchone()
            if not row:
                return False
            if row["remote_id"]:
                conn.execute(
                    "UPDATE pre_leads SET deleted_at=datetime('now','localtime'), updated_at=datetime('now','localtime'), "
                    "sync_pending=1, sync_op='delete' WHERE local_id=?",
                    (local_id,),
                )
            else:
                conn.execute(
                    "UPDATE pre_leads SET deleted_at=datetime('now','localtime'), updated_at=datetime('now','localtime'), "
                    "sync_pending=0 WHERE local_id=?",
                    (local_id,),
                )
            return True


# ---------- scrape_jobs in local_store ----------
def create_job(params_dict, batch_id=None, batch_label=None):
    with _lock:
        with get_conn() as conn:
            cur = conn.execute(
                "INSERT INTO scrape_jobs (params, batch_id, batch_label, status, log) VALUES (?, ?, ?, 'queued', '')",
                (json.dumps(params_dict), batch_id, batch_label),
            )
            return cur.lastrowid


def update_job(job_id, **fields):
    if not fields:
        return
    with _lock:
        with get_conn() as conn:
            sets = ", ".join(f"{k}=?" for k in fields)
            conn.execute(f"UPDATE scrape_jobs SET {sets} WHERE id=?", (*fields.values(), job_id))


def list_jobs(limit=30):
    with _lock:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT id, params, batch_id, batch_label, status, progress, found, inserted, updated, message, created_at, finished_at "
                "FROM scrape_jobs ORDER BY id DESC LIMIT ?",
                (int(limit),),
            ).fetchall()
            return _dict_rows(rows)


def get_job(job_id):
    with _lock:
        with get_conn() as conn:
            row = conn.execute("SELECT * FROM scrape_jobs WHERE id=?", (job_id,)).fetchone()
            return dict(row) if row else None


def get_interrupted_jobs():
    with _lock:
        with get_conn() as conn:
            rows = conn.execute(
                "SELECT * FROM scrape_jobs WHERE status IN ('queued','running') ORDER BY id ASC"
            ).fetchall()
            return _dict_rows(rows)


# ---------- geo_cache in local_store ----------
def cache_get(key):
    with _lock:
        with get_conn() as conn:
            row = conn.execute("SELECT payload FROM geo_cache WHERE cache_key=?", (key[:255],)).fetchone()
            return json.loads(row["payload"]) if row else None


def cache_set(key, value):
    with _lock:
        with get_conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO geo_cache (cache_key, payload, created_at) VALUES (?, ?, datetime('now','localtime'))",
                (key[:255], json.dumps(value)),
            )


def get_meta(key, default=None):
    with _lock:
        with get_conn() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row["value"] if row else default
