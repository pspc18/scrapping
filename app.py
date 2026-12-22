"""Lead Scrapping Tool - Flask web app.

Run:  python app.py   then open http://127.0.0.1:5000
"""
import atexit
import csv
import io
import json
import os
import sys
from datetime import datetime

from flask import Flask, jsonify, render_template, request, send_file, Response
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
import pymysql

import config
import db
import jobs
import local_store

app = Flask(__name__)


@app.errorhandler(pymysql.err.OperationalError)
def handle_db_error(err):
    code = err.args[0] if err.args else 500
    msg = err.args[1] if len(err.args) > 1 else str(err)
    if code == 1226:
        msg = "MySQL hourly connection limit (500/hr) reached for this DB user. Wait for hourly reset or clear user connections in hosting panel."
    return jsonify({"error": f"Database error ({code}): {msg}"}), 503


SORTS = {
    "newest": "local_id DESC",
    "updated": "updated_at DESC, local_id DESC",
    "name": "name ASC",
}

EXPORT_COLS = [
    ("id", "ID"),
    ("batch_label", "Batch"),
    ("name", "Name / Firm"),
    ("mobile", "Mobile"),
    ("mobile2", "Mobile 2 / WhatsApp"),
    ("email", "Email"),
    ("city", "City"),
    ("address", "Address"),
    ("source", "Source"),
    ("status", "Status"),
    ("notes", "Notes"),
    ("created_at", "Added On"),
]

PRE_LEAD_STATUSES = [
    "pending",
    "called",
    "interested",
    "not_interested",
    "converted",
    "rejected",
]


def _enrich_row(r):
    meta = db.parse_pre_lead_meta(r)
    out = dict(r)
    out.update(meta)
    return out


def build_where(args):
    where = ["deleted_at IS NULL"]
    params = []

    batch_id = args.get("batch_id", "").strip()
    if batch_id:
        where.append("batch_id=?")
        params.append(batch_id)

    status = args.get("status", "").strip()
    if status:
        if status == "converted":
            where.append("(status='converted' OR is_converted=1)")
        else:
            where.append("status=?")
            params.append(status)

    source = args.get("source", "").strip()
    if source:
        where.append("source=?")
        params.append(source)

    btype = args.get("business_type", "").strip()
    if btype:
        where.append("(COALESCE(notes,'') LIKE ? OR COALESCE(raw_text,'') LIKE ?)")
        params.extend([f"%Type: {btype}%", f"%Type: {btype}%"])

    for loc_key, label in (("country", "Country"), ("state", "State"), ("district", "District"), ("city", "City")):
        val = args.get(loc_key, "").strip()
        if val:
            like = f"%{val}%"
            where.append("(COALESCE(city,'') LIKE ? OR COALESCE(address,'') LIKE ? OR COALESCE(raw_text,'') LIKE ?)")
            params.extend([like, like, f"%{label}: {val}%"])

    wa = args.get("whatsapp", "").strip()
    if wa == "any":
        where.append("(COALESCE(notes,'') LIKE '%WA: verified%' OR COALESCE(notes,'') LIKE '%WA: probable%' OR (mobile IS NOT NULL AND mobile<>''))")
    elif wa in ("verified", "probable"):
        where.append("(COALESCE(notes,'') LIKE ? OR COALESCE(raw_text,'') LIKE ?)")
        params.extend([f"%WA: {wa}%", f"%WA: {wa}%"])
    elif wa == "none":
        where.append("(COALESCE(notes,'') NOT LIKE '%WA: verified%' AND COALESCE(notes,'') NOT LIKE '%WA: probable%')")

    if args.get("has_phone") == "1":
        where.append("((mobile IS NOT NULL AND mobile<>'') OR (mobile2 IS NOT NULL AND mobile2<>''))")
    if args.get("has_email") == "1":
        where.append("(email IS NOT NULL AND email<>'')")

    q = args.get("q", "").strip()
    if q:
        like = f"%{q}%"
        where.append(
            "(COALESCE(name,'') LIKE ? OR COALESCE(mobile,'') LIKE ? OR COALESCE(mobile2,'') LIKE ? "
            "OR COALESCE(email,'') LIKE ? OR COALESCE(city,'') LIKE ? OR COALESCE(address,'') LIKE ? "
            "OR COALESCE(notes,'') LIKE ? OR COALESCE(batch_label,'') LIKE ? OR COALESCE(raw_text,'') LIKE ?)"
        )
        params.extend([like] * 9)

    return "WHERE " + " AND ".join(where), params


@app.route("/")
def index():
    return render_template(
        "dashboard.html",
        active_page="dashboard",
        has_google=bool(config.GOOGLE_PLACES_API_KEY),
        presets=config.BUSINESS_PRESETS,
        statuses=PRE_LEAD_STATUSES,
    )


@app.route("/leads")
def page_leads():
    return render_template(
        "leads.html",
        active_page="leads",
        has_google=bool(config.GOOGLE_PLACES_API_KEY),
        presets=config.BUSINESS_PRESETS,
        statuses=PRE_LEAD_STATUSES,
    )


@app.route("/scraper")
def page_scraper():
    return render_template(
        "scraper.html",
        active_page="scraper",
        has_google=bool(config.GOOGLE_PLACES_API_KEY),
        presets=config.BUSINESS_PRESETS,
        statuses=PRE_LEAD_STATUSES,
    )


@app.route("/jobs")
def page_jobs():
    return render_template(
        "jobs.html",
        active_page="jobs",
        has_google=bool(config.GOOGLE_PLACES_API_KEY),
        presets=config.BUSINESS_PRESETS,
        statuses=PRE_LEAD_STATUSES,
    )


@app.get("/api/leads")
def api_leads():
    where, params = build_where(request.args)
    page = max(1, int(request.args.get("page", 1)))
    per = min(500, max(10, int(request.args.get("per_page", 50))))
    order = SORTS.get(request.args.get("sort"), SORTS["newest"])
    total = local_store.count_local_pre_leads(where, params)
    rows = local_store.query_local_pre_leads(where, params, order_sql=order, limit=per, offset=(page - 1) * per)
    return jsonify({"total": total, "page": page, "per_page": per, "rows": [_enrich_row(r) for r in rows]})


@app.get("/api/filters")
def api_filters():
    """Distinct filter values present in local persistent `pre_leads` storage."""
    batches, sources, db_statuses = local_store.filters_local_pre_leads()
    st_list = list(PRE_LEAD_STATUSES)
    for r in db_statuses:
        s = r.get("status")
        if s and s not in st_list:
            st_list.append(s)
    return jsonify({
        "batches": [
            {"id": b["batch_id"], "name": b["batch_label"] or b["batch_id"], "count": b["cnt"]}
            for b in batches
        ],
        "sources": [r["source"] for r in sources],
        "statuses": st_list,
        "category_counts": {
            k: local_store.count_local_pre_leads(
                "WHERE deleted_at IS NULL AND (COALESCE(notes,'') LIKE ? OR COALESCE(raw_text,'') LIKE ?)",
                [f"%Type: {k}%", f"%Type: {k}%"],
            )
            for k in config.BUSINESS_PRESETS
        },
    })


@app.get("/api/stats")
def api_stats():
    where, params = build_where(request.args)
    out = local_store.stats_local_pre_leads(where, params)
    out["pending_sync"] = local_store.count_pending_sync()
    out["batch_size"] = db.BATCH_SYNC_SIZE
    return jsonify(out)


@app.post("/api/sync/push")
def api_sync_push():
    """Manually push all pending local pre_leads to remote MySQL."""
    res = db.flush_pending_to_remote(batch_size=db.BATCH_SYNC_SIZE, flush_all=True)
    if res.get("error"):
        return jsonify(res), 503
    return jsonify(res)


@app.post("/api/sync/pull")
def api_sync_pull():
    """Manually refresh local persistent storage from remote MySQL `pre_leads`."""
    try:
        count = db.pull_from_remote()
        return jsonify({"pulled": count, "pending": local_store.count_pending_sync()})
    except Exception as e:
        return jsonify({"error": str(e)}), 503


@app.patch("/api/leads/<int:lead_id>")
def api_update_lead(lead_id):
    data = request.get_json(force=True)
    allowed = {}
    for k in ("name", "mobile", "mobile2", "email", "city", "address", "notes", "status"):
        if k in data:
            allowed[k] = data[k]
    if not allowed:
        return jsonify({"error": "nothing to update"}), 400
    ok = local_store.update_local_pre_lead(lead_id, allowed)
    if not ok:
        return jsonify({"error": "not found"}), 404
    if local_store.count_pending_sync() >= db.BATCH_SYNC_SIZE:
        db.flush_pending_to_remote(batch_size=db.BATCH_SYNC_SIZE, flush_all=False)
    return jsonify({"ok": True})


@app.delete("/api/leads/<int:lead_id>")
def api_delete_lead(lead_id):
    local_store.delete_local_pre_lead(lead_id)
    if local_store.count_pending_sync() >= db.BATCH_SYNC_SIZE:
        db.flush_pending_to_remote(batch_size=db.BATCH_SYNC_SIZE, flush_all=False)
    return jsonify({"ok": True})


@app.get("/api/export")
def api_export():
    where, params = build_where(request.args)
    rows = [_enrich_row(r) for r in local_store.query_local_pre_leads(where, params, order_sql="local_id DESC")]
    fmt = request.args.get("format", "xlsx")
    stamp = datetime.now().strftime("%Y%m%d_%H%M")
    if fmt == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow([h for _, h in EXPORT_COLS])
        for r in rows:
            w.writerow([r.get(k) if r.get(k) is not None else "" for k, _ in EXPORT_COLS])
        return Response(
            "\ufeff" + buf.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment; filename=pre_leads_{stamp}.csv"},
        )
    wb = Workbook()
    ws = wb.active
    ws.title = "Pre-Leads"
    ws.append([h for _, h in EXPORT_COLS])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F6F5C")
    for r in rows:
        ws.append([(str(r[k]) if k == "created_at" and r.get(k) else r.get(k)) for k, _ in EXPORT_COLS])
    widths = {"A": 10, "B": 38, "C": 34, "D": 16, "E": 18, "F": 26, "G": 18, "H": 44, "I": 14, "J": 14, "K": 40}
    for col, wd in widths.items():
        ws.column_dimensions[col].width = wd
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    return send_file(
        out,
        as_attachment=True,
        download_name=f"pre_leads_{stamp}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


# ---------------- scraping jobs ----------------
@app.get("/api/admin-areas")
def api_admin_areas():
    """States (or districts when ?state= given) of a country, live from OpenStreetMap."""
    cc = request.args.get("country", "").upper()
    if not cc:
        return jsonify([])
    try:
        return jsonify(jobs.list_admin_areas(cc, request.args.get("state") or None,
                                             request.args.get("level") or None))
    except Exception as e:
        return jsonify({"error": str(e)}), 502


@app.get("/api/jobs")
def api_jobs():
    return jsonify(local_store.list_jobs(limit=30))


@app.get("/api/jobs/<int:job_id>")
def api_job(job_id):
    return jsonify(local_store.get_job(job_id))


@app.post("/api/jobs")
def api_start_job():
    p = request.get_json(force=True)
    countries = [c.upper() for c in p.get("countries", []) if c]
    if not countries:
        return jsonify({"error": "Kam se kam ek country select karo"}), 400
    if p.get("source") in ("google", "both") and not config.GOOGLE_PLACES_API_KEY:
        return jsonify({"error": "Google source ke liye .env me GOOGLE_PLACES_API_KEY daalo"}), 400
    if p.get("district") and not p.get("state"):
        return jsonify({"error": "District ke saath State bhi select karo"}), 400
    btype = (p.get("business_type") or "library").strip().lower()
    preset_kw = (config.BUSINESS_PRESETS.get(btype) or {}).get("keywords") or config.DEFAULT_KEYWORDS
    params = {
        "countries": countries,
        "state": (p.get("state") or "").strip() or None,
        "district": (p.get("district") or "").strip() or None,
        "city": (p.get("city") or "").strip() or None,
        "business_type": btype,
        "source": p.get("source", "gmaps_free"),
        "split_districts": bool(p.get("split_districts", True)),
        "district_level": p.get("district_level") or None,
        "keywords": [k.strip() for k in p.get("keywords", []) if k.strip()] or preset_kw,
        "deep_scrape": bool(p.get("deep_scrape", True)),
        "crawl_websites": bool(p.get("crawl_websites", True)),
        "only_with_phone": bool(p.get("only_with_phone", False)),
    }
    return jsonify({"job_id": jobs.start_job(params)})


@app.post("/api/jobs/<int:job_id>/pause")
def api_pause_job(job_id):
    return jsonify({"ok": jobs.pause_job(job_id)})


@app.post("/api/jobs/<int:job_id>/resume")
def api_resume_job(job_id):
    return jsonify({"ok": jobs.resume_job(job_id)})


@app.post("/api/jobs/<int:job_id>/stop")
def api_stop_job(job_id):
    return jsonify({"ok": jobs.stop_job(job_id)})


@app.template_filter("tojson_safe")
def tojson_safe(v):
    return json.dumps(v)


@app.get("/health")
def health():
    return jsonify({"status": "ok", "pid": os.getpid()})


if __name__ == "__main__":
    data_dir = os.path.join(config.BASE_DIR, "data")
    os.makedirs(data_dir, exist_ok=True)

    # pythonw.exe sets stdout/stderr to None; redirect to data/server.log so print() and Flask logs never fail
    if "--background" in sys.argv or sys.stdout is None or sys.stderr is None:
        log_path = os.path.join(data_dir, "server.log")
        log_file = open(log_path, "a", encoding="utf-8", buffering=1)
        sys.stdout = log_file
        sys.stderr = log_file

    pid_path = os.path.join(data_dir, "server.pid")
    with open(pid_path, "w", encoding="utf-8") as pf:
        pf.write(str(os.getpid()))
    atexit.register(lambda: os.path.exists(pid_path) and os.remove(pid_path))

    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] Starting Lead Scrapping server (PID {os.getpid()})...")
    print(f"Connecting to MySQL '{config.DB_NAME}' (CRM `pre_leads` table)...")
    db.init_db()
    jobs.mark_orphans()
    print(f"Open http://{config.HOST}:{config.PORT} in your browser")
    app.run(host=config.HOST, port=config.PORT, debug=False, threaded=True)
