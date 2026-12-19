"""Lead Scrapping Tool - Flask web app.

Run:  python app.py   then open http://127.0.0.1:5000
"""
import csv
import io
import json
from datetime import datetime

from flask import Flask, jsonify, render_template, request, send_file, Response
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
import pymysql

import config
import db
import jobs

app = Flask(__name__)


@app.errorhandler(pymysql.err.OperationalError)
def handle_db_error(err):
    code = err.args[0] if err.args else 500
    msg = err.args[1] if len(err.args) > 1 else str(err)
    if code == 1226:
        msg = "MySQL hourly connection limit (500/hr) reached for this DB user. Wait for hourly reset or clear user connections in hosting panel."
    return jsonify({"error": f"Database error ({code}): {msg}"}), 503

SORTS = {
    "newest": "id DESC",
    "updated": "updated_at DESC, id DESC",
    "name": "name ASC",
}

EXPORT_COLS = [
    ("id", "ID"),
    ("name", "Name / Firm"),
    ("mobile", "Mobile"),
    ("mobile2", "Mobile 2 / WhatsApp"),
    ("email", "Email"),
    ("address", "Address"),
    ("department_label", "Department"),
    ("status_name", "Status"),
    ("enquiry_status_id", "Status ID"),
    ("lead_from", "Lead From"),
    ("remark", "Remark"),
    ("message", "Message"),
    ("created_at", "Added On"),
]


def _enrich_row(r, status_map=None):
    meta = db.parse_enquiry_meta(r)
    out = dict(r)
    out.update(meta)
    smap = status_map if status_map is not None else db.get_status_map()
    sid = r.get("enquiry_status_id")
    st_info = smap.get(int(sid)) if sid is not None and str(sid).isdigit() else None
    out["status_name"] = st_info["name"] if st_info else (config.CRM_ENQUIRY_STATUS_NAME if sid == db.get_default_enquiry_status_id() else "Pending")
    out["status_color"] = st_info["color"] if st_info else "primary"
    return out


def build_where(args):
    where = ["deleted_at IS NULL"]
    params = []

    dept = args.get("department_id", "").strip()
    if dept and dept.isdigit():
        where.append("department_id=%s")
        params.append(int(dept))

    st_id = args.get("enquiry_status_id", "").strip()
    if st_id and st_id.isdigit():
        where.append("enquiry_status_id=%s")
        params.append(int(st_id))

    lead_from = args.get("lead_from", "").strip()
    if lead_from:
        where.append("lead_from=%s")
        params.append(lead_from)

    source = args.get("source", "").strip()
    if source:
        where.append("(lead_from LIKE %s OR message LIKE %s)")
        params.extend([f"%{source}%", f"%Source: {source}%"])

    btype = args.get("business_type", "").strip()
    if btype:
        dept_id = config.resolve_department_id(btype)
        where.append("(department_id=%s OR remark LIKE %s)")
        params.extend([dept_id, f"%Type: {btype}%"])

    for loc_key, label in (("country", "Country"), ("state", "State"), ("district", "District"), ("city", "City")):
        val = args.get(loc_key, "").strip()
        if val:
            like = f"%{val}%"
            where.append(f"(message LIKE %s OR address LIKE %s)")
            params.extend([f"%{label}: {val}%", like])

    wa = args.get("whatsapp", "").strip()
    if wa == "any":
        where.append("(remark LIKE '%WA: verified%' OR remark LIKE '%WA: probable%' OR (mobile IS NOT NULL AND mobile<>''))")
    elif wa in ("verified", "probable"):
        where.append("remark LIKE %s")
        params.append(f"%WA: {wa}%")
    elif wa == "none":
        where.append("(remark IS NULL OR (remark NOT LIKE '%WA: verified%' AND remark NOT LIKE '%WA: probable%'))")

    if args.get("has_phone") == "1":
        where.append("((mobile IS NOT NULL AND mobile<>'') OR (mobile2 IS NOT NULL AND mobile2<>''))")
    if args.get("has_email") == "1":
        where.append("(email IS NOT NULL AND email<>'')")

    q = args.get("q", "").strip()
    if q:
        like = f"%{q}%"
        where.append(
            "(name LIKE %s OR mobile LIKE %s OR mobile2 LIKE %s OR email LIKE %s "
            "OR address LIKE %s OR remark LIKE %s OR message LIKE %s OR lead_from LIKE %s)"
        )
        params.extend([like] * 8)

    return "WHERE " + " AND ".join(where), params


@app.route("/")
def index():
    return render_template(
        "index.html",
        has_google=bool(config.GOOGLE_PLACES_API_KEY),
        presets=config.BUSINESS_PRESETS,
        departments=config.DEPARTMENT_LABELS,
    )


@app.get("/api/leads")
def api_leads():
    where, params = build_where(request.args)
    page = max(1, int(request.args.get("page", 1)))
    per = min(500, max(10, int(request.args.get("per_page", 50))))
    order = SORTS.get(request.args.get("sort"), SORTS["newest"])
    total = db.query(f"SELECT COUNT(*) c FROM enquiries {where}", params, one=True)["c"]
    rows = db.query(
        f"SELECT * FROM enquiries {where} ORDER BY {order} LIMIT %s OFFSET %s",
        params + [per, (page - 1) * per],
    )
    smap = db.get_status_map()
    return jsonify({"total": total, "page": page, "per_page": per, "rows": [_enrich_row(r, smap) for r in rows]})


@app.get("/api/filters")
def api_filters():
    """Distinct filter values present in `enquiries` and active CRM statuses."""
    depts = db.query(
        "SELECT DISTINCT department_id FROM enquiries WHERE deleted_at IS NULL AND department_id IS NOT NULL ORDER BY department_id"
    )
    sources = db.query(
        "SELECT DISTINCT lead_from FROM enquiries WHERE deleted_at IS NULL AND lead_from IS NOT NULL AND lead_from<>'' ORDER BY lead_from"
    )
    smap = db.get_status_map(refresh=True)
    default_sid = db.get_default_enquiry_status_id()
    status_opts = [
        {"id": sid, "name": info["name"]}
        for sid, info in smap.items()
        if info.get("active", True) or sid == default_sid
    ]
    return jsonify({
        "departments": [
            {"id": int(r["department_id"]), "name": config.DEPARTMENT_LABELS.get(int(r["department_id"]), f"Dept {r['department_id']}")}
            for r in depts if str(r["department_id"]).isdigit()
        ],
        "lead_from": [r["lead_from"] for r in sources],
        "statuses": status_opts,
        "default_status_id": default_sid,
    })


@app.get("/api/stats")
def api_stats():
    where, params = build_where(request.args)
    s = db.query(
        f"""SELECT COUNT(*) total,
            SUM(remark LIKE '%%WA: verified%%') wa_verified,
            SUM(remark LIKE '%%WA: probable%%' OR (remark NOT LIKE '%%WA: verified%%' AND mobile IS NOT NULL AND mobile<>'')) wa_probable,
            SUM((mobile IS NOT NULL AND mobile<>'') OR (mobile2 IS NOT NULL AND mobile2<>'')) with_phone,
            SUM(email IS NOT NULL AND email<>'') with_email,
            COUNT(DISTINCT department_id) departments,
            COUNT(DISTINCT lead_from) sources
            FROM enquiries {where}""",
        params,
        one=True,
    )
    return jsonify({k: int(v or 0) for k, v in s.items()})


@app.patch("/api/leads/<int:lead_id>")
def api_update_lead(lead_id):
    data = request.get_json(force=True)
    allowed = {}
    for k in ("name", "mobile", "mobile2", "email", "address", "remark", "message", "lead_from"):
        if k in data:
            allowed[k] = data[k]
    for k in ("department_id", "enquiry_status_id", "type"):
        if k in data and str(data[k]).isdigit():
            allowed[k] = int(data[k])
    if not allowed:
        return jsonify({"error": "nothing to update"}), 400
    sets = ", ".join(f"`{k}`=%s" for k in allowed)
    db.execute(f"UPDATE enquiries SET {sets}, updated_at=NOW() WHERE id=%s AND deleted_at IS NULL", (*allowed.values(), lead_id))
    return jsonify({"ok": True})


@app.delete("/api/leads/<int:lead_id>")
def api_delete_lead(lead_id):
    db.execute("UPDATE enquiries SET deleted_at=NOW(), updated_at=NOW() WHERE id=%s", (lead_id,))
    return jsonify({"ok": True})


@app.get("/api/export")
def api_export():
    where, params = build_where(request.args)
    rows = [_enrich_row(r) for r in db.query(f"SELECT * FROM enquiries {where} ORDER BY id DESC", params)]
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
            headers={"Content-Disposition": f"attachment; filename=crm_leads_{stamp}.csv"},
        )
    wb = Workbook()
    ws = wb.active
    ws.title = "Enquiries"
    ws.append([h for _, h in EXPORT_COLS])
    for c in ws[1]:
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor="1F6F5C")
    for r in rows:
        ws.append([(str(r[k]) if k == "created_at" and r.get(k) else r.get(k)) for k, _ in EXPORT_COLS])
    widths = {"A": 10, "B": 36, "C": 16, "D": 18, "E": 28, "F": 48, "G": 14, "I": 24, "J": 40, "K": 40}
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
        download_name=f"crm_leads_{stamp}.xlsx",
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
    return jsonify(db.query("SELECT id, params, status, progress, found, inserted, updated, message, "
                            "created_at, finished_at FROM scrape_jobs ORDER BY id DESC LIMIT 30"))


@app.get("/api/jobs/<int:job_id>")
def api_job(job_id):
    return jsonify(db.query("SELECT * FROM scrape_jobs WHERE id=%s", (job_id,), one=True))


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
        "crawl_websites": bool(p.get("crawl_websites", True)),
        "only_with_phone": bool(p.get("only_with_phone", False)),
    }
    return jsonify({"job_id": jobs.start_job(params)})


@app.post("/api/jobs/<int:job_id>/stop")
def api_stop_job(job_id):
    return jsonify({"ok": jobs.stop_job(job_id)})


@app.template_filter("tojson_safe")
def tojson_safe(v):
    return json.dumps(v)


if __name__ == "__main__":
    print(f"Connecting to MySQL '{config.DB_NAME}' (CRM `enquiries` table)...")
    db.init_db()
    jobs.mark_orphans()
    print(f"Open http://{config.HOST}:{config.PORT} in your browser")
    app.run(host=config.HOST, port=config.PORT, debug=False, threaded=True)
