"""Background scrape jobs (run in threads, progress & checkpoints stored in persistent local_store)."""
import json
import os
import threading
import traceback
from datetime import datetime

import config
import db
import local_store
from scrapers import osm, google_places, gmaps_free, website
from scrapers.phone_utils import pick_numbers, normalize

with open(os.path.join(config.BASE_DIR, "static", "countries.json"), encoding="utf-8") as f:
    COUNTRIES = {c["code"]: c["name"] for c in json.load(f)}
with open(os.path.join(config.BASE_DIR, "static", "india_areas.json"), encoding="utf-8") as f:
    INDIA_AREAS = json.load(f)

_stop_flags = {}
_pause_events = {}


class JobStopped(Exception):
    pass


def _job_target_label(params):
    parts = [params.get("city"), params.get("district"), params.get("state")]
    clean = [p for p in parts if p]
    if not clean:
        cs = params.get("countries") or []
        clean = [",".join(cs[:3]) + ("..." if len(cs) > 3 else "")]
    return ", ".join(clean)


class Job:
    def __init__(self, job_id, params, resume_row=None):
        self.id = job_id
        self.p = params
        if resume_row:
            raw_log = resume_row.get("log") or ""
            self.lines = raw_log.splitlines()[-400:] if raw_log else []
            self.found = int(resume_row.get("found") or 0)
            self.inserted = int(resume_row.get("inserted") or 0)
            self.updated = int(resume_row.get("updated") or 0)
            self.batch_id = resume_row.get("batch_id")
            self.batch_label = resume_row.get("batch_label")
            try:
                self.checkpoint = json.loads(resume_row.get("checkpoint") or "{}")
            except Exception:
                self.checkpoint = {}
        else:
            self.lines = []
            self.found = self.inserted = self.updated = 0
            self.batch_id = None
            self.batch_label = None
            self.checkpoint = {}

        if not self.batch_id or not self.batch_label:
            bid, blbl = db.make_batch_info(
                params.get("business_type"),
                _job_target_label(params),
            )
            self.batch_id = self.batch_id or bid
            self.batch_label = self.batch_label or blbl
            local_store.update_job(self.id, batch_id=self.batch_id, batch_label=self.batch_label)

    # ---------------- logging / progress ----------------
    def log(self, msg):
        line = f"[{datetime.now():%H:%M:%S}] {msg}"
        print(f"job#{self.id} {line}")
        self.lines = (self.lines + [line])[-400:]
        local_store.update_job(
            self.id,
            log="\n".join(self.lines),
            message=msg[:500],
            found=self.found,
            inserted=self.inserted,
            updated=self.updated,
        )

    def progress(self, done, total):
        pct = int(done * 100 / total) if total else 100
        local_store.update_job(self.id, progress=pct)

    def save_checkpoint(self, country_idx, loc_idx, kw_idx=-1):
        self.checkpoint = {
            "country_idx": country_idx,
            "loc_idx": loc_idx,
            "kw_idx": kw_idx,
        }
        local_store.update_job(
            self.id,
            checkpoint=json.dumps(self.checkpoint),
            found=self.found,
            inserted=self.inserted,
            updated=self.updated,
        )

    def check_stop(self):
        if _stop_flags.get(self.id) and _stop_flags[self.id].is_set():
            raise JobStopped()
        pause_ev = _pause_events.get(self.id)
        if pause_ev and not pause_ev.is_set():
            self.log("Job paused by user")
            local_store.update_job(self.id, status="paused", message="Paused by user")
            while not pause_ev.is_set():
                if _stop_flags.get(self.id) and _stop_flags[self.id].is_set():
                    raise JobStopped()
                pause_ev.wait(0.4)
            local_store.update_job(self.id, status="running", message="Resumed by user")
            self.log("Job resumed by user")

    # ---------------- locations ----------------
    def locations(self, cc):
        """Return list of {area_id, state, district, city} to scrape for one country."""
        want_state = self.p.get("state")
        want_dist = self.p.get("district")
        want_city = self.p.get("city")
        source = self.p.get("source", "gmaps_free")

        if want_city:
            return [{"area_id": None, "state": want_state, "district": want_dist or want_city, "city": want_city}]

        if cc == "IN" and source == "gmaps_free":
            return self._india_offline_locations(want_state, want_dist)

        try:
            st_lvl, dist_lvl = osm.levels_for(cc)
            if self.p.get("district_level"):
                dist_lvl = int(self.p["district_level"])
            country_aid = osm.country_area_id(cc, self.log)
            states = osm.sub_areas(country_aid, st_lvl, self.log)

            if want_state:
                s = osm.find_named(states, want_state)
                if not s:
                    raise RuntimeError(f"State '{want_state}' not found in {COUNTRIES.get(cc, cc)}")
                states = [s]
            if not states:
                return [{"area_id": country_aid, "state": None, "district": None, "city": None}]

            locs = []
            split = self.p.get("split_districts", True) or bool(want_dist)
            for s in states:
                if not split:
                    locs.append({"area_id": s["area_id"], "state": s["name"], "district": None, "city": None})
                    continue
                self.check_stop()
                dists = osm.sub_areas(s["area_id"], dist_lvl, self.log)
                if want_dist:
                    d = osm.find_named(dists, want_dist)
                    if not d:
                        raise RuntimeError(f"District '{want_dist}' not found in {s['name']} "
                                           f"(try another district level)")
                    dists = [d]
                if dists:
                    locs += [{"area_id": d["area_id"], "state": s["name"], "district": d["name"], "city": None}
                             for d in dists]
                else:
                    locs.append({"area_id": s["area_id"], "state": s["name"], "district": None, "city": None})
            return locs
        except JobStopped:
            raise
        except Exception as e:
            if cc == "IN" and source != "osm":
                self.log(f"Using built-in India areas list (OSM unavailable: {e})")
                return self._india_offline_locations(want_state, want_dist)
            raise

    def _india_offline_locations(self, want_state=None, want_dist=None):
        states = [want_state] if want_state else list(INDIA_AREAS.keys())
        locs = []
        split = self.p.get("split_districts", True) or bool(want_dist)
        for st in states:
            dists = INDIA_AREAS.get(st, [])
            if not split:
                locs.append({"area_id": None, "state": st, "district": None, "city": None})
                continue
            if want_dist:
                dists = [d for d in dists if want_dist.lower() in d.lower()] or [want_dist]
            if dists:
                locs += [{"area_id": None, "state": st, "district": d, "city": None} for d in dists]
            else:
                locs.append({"area_id": None, "state": st, "district": None, "city": None})
        return locs

    # ---------------- per lead ----------------
    def finalize_and_save(self, raw):
        cc = raw.get("country_code")
        wa_verified = None
        if raw.get("raw_whatsapp"):
            wa_verified, _ = normalize(raw["raw_whatsapp"], cc)

        extra_phones = []
        if self.p.get("crawl_websites", config.CRAWL_WEBSITES) and raw.get("website"):
            info = website.crawl(raw["website"])
            if info["whatsapp"] and not wa_verified:
                wa_verified, _ = normalize(info["whatsapp"][0], cc)
            if info["emails"] and not raw.get("email"):
                raw["email"] = info["emails"][0]
            extra_phones = info["phones"]

        disp, e164, mobile, wa_status = pick_numbers(raw.get("raw_phones", []) + extra_phones, cc)
        lead = dict(raw)
        lead["business_type"] = raw.get("business_type") or self.p.get("business_type") or "library"
        lead["phone"] = disp
        lead["phone_e164"] = e164 or wa_verified
        if wa_verified:
            lead["whatsapp_number"], lead["whatsapp_status"] = wa_verified, "verified"
        else:
            lead["whatsapp_number"], lead["whatsapp_status"] = mobile, wa_status

        if self.p.get("only_with_phone") and not lead["phone_e164"]:
            return
        self.found += 1
        res = db.save_lead(lead, batch_id=self.batch_id, batch_label=self.batch_label)
        if res == "inserted":
            self.inserted += 1
        elif res == "updated":
            self.updated += 1

    # ---------------- main ----------------
    def run(self):
        local_store.update_job(self.id, status="running")
        try:
            countries = self.p.get("countries") or []
            if countries == ["ALL"]:
                countries = list(COUNTRIES.keys())
            source = self.p.get("source", "gmaps_free")
            keywords = self.p.get("keywords") or config.DEFAULT_KEYWORDS
            seen_gmaps = set()

            start_ci = int(self.checkpoint.get("country_idx", 0))
            start_li = int(self.checkpoint.get("loc_idx", 0))
            start_ki = int(self.checkpoint.get("kw_idx", -1))
            if start_ci > 0 or start_li > 0 or start_ki >= 0:
                self.log(f"Resuming from checkpoint (country={start_ci + 1}, area={start_li + 1}, kw={start_ki + 1})...")

            gm_ctx = gmaps_free.FreeGMapsSession(self.log) if source in ("gmaps_free", "all") else None
            gm = gm_ctx.__enter__() if gm_ctx else None
            try:
                for ci, cc in enumerate(countries):
                    if ci < start_ci:
                        continue
                    self.check_stop()
                    cname = COUNTRIES.get(cc, cc)
                    self.log(f"Country {ci + 1}/{len(countries)}: {cname} - preparing areas...")
                    try:
                        locs = self.locations(cc)
                    except JobStopped:
                        raise
                    except Exception as e:
                        self.log(f"Skipped {cname}: {e}")
                        continue
                    self.log(f"{cname}: {len(locs)} area(s) to scan (Batch: {self.batch_label})")

                    for li, loc in enumerate(locs):
                        if ci == start_ci and li < start_li:
                            continue
                        self.check_stop()
                        label = ", ".join(x for x in (loc.get("city"), loc["district"], loc["state"], cname) if x)
                        before = self.found
                        try:
                            if source in ("gmaps_free", "all"):
                                deep = bool(self.p.get("deep_scrape", True))
                                for ki, kw in enumerate(keywords):
                                    if ci == start_ci and li == start_li and ki <= start_ki:
                                        continue
                                    self.check_stop()
                                    self.log(f"Searching Google Maps (Free{' · Deep' if deep else ''}): '{kw} in {label}'")
                                    discovered_areas = []
                                    for raw in gm.search(
                                        f"{kw} in {label}", cname, cc,
                                        state=loc["state"], district=loc["district"], city=loc.get("city"),
                                        seen_ids=seen_gmaps, max_scrolls=60 if deep else 25,
                                        stop_check=self.check_stop,
                                    ):
                                        self.check_stop()
                                        a = (raw.get("area") or "").strip()
                                        if a and a.lower() not in (x.lower() for x in discovered_areas):
                                            discovered_areas.append(a)
                                        self.finalize_and_save(raw)

                                    if deep:
                                        sub_targets = discovered_areas[:8] + [
                                            f"{d} {label}" for d in ("north", "south", "east", "west", "central")
                                        ]
                                        for sub in sub_targets:
                                            self.check_stop()
                                            sub_q = f"{kw} in {sub}, {label}" if sub in discovered_areas else f"{kw} in {sub}"
                                            self.log(f"Deep scan sub-area: '{sub_q}'")
                                            for raw in gm.search(
                                                sub_q, cname, cc,
                                                state=loc["state"], district=loc["district"], city=loc.get("city"),
                                                seen_ids=seen_gmaps, max_scrolls=30,
                                                stop_check=self.check_stop,
                                            ):
                                                self.check_stop()
                                                self.finalize_and_save(raw)
                                    self.save_checkpoint(ci, li, ki)
                            if source in ("osm", "both", "all") and loc.get("area_id"):
                                els = osm.fetch_libraries(loc["area_id"], self.log)
                                for e in els:
                                    self.check_stop()
                                    raw = osm.parse_element(e, cname, cc, loc["state"], loc["district"])
                                    if raw:
                                        self.finalize_and_save(raw)
                            if source in ("google", "both"):
                                for ki, kw in enumerate(keywords):
                                    if ci == start_ci and li == start_li and ki <= start_ki:
                                        continue
                                    self.check_stop()
                                    for pl in google_places.search(f"{kw} in {label}", cc, log=self.log):
                                        raw = google_places.parse_place(pl)
                                        if not raw or not raw.get("firm_name"):
                                            continue
                                        raw["state"] = raw["state"] or loc["state"]
                                        raw["district"] = raw["district"] or loc["district"]
                                        raw["country"] = raw["country"] or cname
                                        raw["country_code"] = raw["country_code"] or cc
                                        self.finalize_and_save(raw)
                                    self.save_checkpoint(ci, li, ki)
                        except JobStopped:
                            raise
                        except Exception as e:
                            self.log(f"Error in {label}: {e}")
                        self.save_checkpoint(ci, li + 1, -1)
                        pending = local_store.count_pending_sync()
                        self.log(f"{label}: {self.found - before} leads "
                                 f"(total {self.found}, new {self.inserted}, merged {self.updated}, pending DB sync {pending}/{db.BATCH_SYNC_SIZE})")
                        self.progress(ci * 100 + int((li + 1) * 100 / len(locs)), len(countries) * 100)
            finally:
                if gm_ctx:
                    gm_ctx.__exit__(None, None, None)

            # Flush remaining <100 leads from this job into remote `pre_leads` right on finish
            sync_res = db.flush_pending_to_remote(batch_size=db.BATCH_SYNC_SIZE, flush_all=True)
            self.progress(1, 1)
            self.log(
                f"Finished. Leads found {self.found}, new {self.inserted}, merged {self.updated}. "
                f"Synced {sync_res.get('synced', 0)}, pending: {sync_res.get('pending', 0)}"
            )
            local_store.update_job(self.id, status="done", finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        except JobStopped:
            sync_res = db.flush_pending_to_remote(batch_size=db.BATCH_SYNC_SIZE, flush_all=True)
            self.log(f"Stopped by user (synced {sync_res.get('synced', 0)}, pending {sync_res.get('pending', 0)})")
            local_store.update_job(self.id, status="stopped", finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        except Exception as e:
            traceback.print_exc()
            self.log(f"FAILED: {e}")
            local_store.update_job(self.id, status="failed", finished_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
        finally:
            _stop_flags.pop(self.id, None)
            _pause_events.pop(self.id, None)


def _spawn_job(job_id, params, resume_row=None):
    _stop_flags[job_id] = threading.Event()
    ev = threading.Event()
    ev.set()
    _pause_events[job_id] = ev
    threading.Thread(target=Job(job_id, params, resume_row=resume_row).run, daemon=True).start()


def start_job(params):
    bid, blbl = db.make_batch_info(params.get("business_type"), _job_target_label(params))
    job_id = local_store.create_job(params, batch_id=bid, batch_label=blbl)
    _spawn_job(job_id, params)
    return job_id


def pause_job(job_id):
    ev = _pause_events.get(job_id)
    if ev and ev.is_set():
        ev.clear()
        local_store.update_job(job_id, message="Pausing after current step...")
        return True
    return False


def resume_job(job_id):
    ev = _pause_events.get(job_id)
    if ev:
        ev.set()
        return True
    row = local_store.get_job(job_id)
    if row and row.get("status") in ("paused", "stopped"):
        try:
            params = json.loads(row.get("params") or "{}")
        except Exception:
            return False
        _spawn_job(job_id, params, resume_row=row)
        return True
    return False


def stop_job(job_id):
    ev = _stop_flags.get(job_id)
    if ev:
        ev.set()
        pev = _pause_events.get(job_id)
        if pev:
            pev.set()
        return True
    return False


def mark_orphans():
    """Resume any jobs left 'queued' or 'running' from before a restart/crash."""
    interrupted = local_store.get_interrupted_jobs()
    for row in interrupted:
        jid = row["id"]
        if jid in _stop_flags:
            continue
        try:
            params = json.loads(row.get("params") or "{}")
        except Exception:
            local_store.update_job(jid, status="failed", message="Invalid params on resume")
            continue
        _spawn_job(jid, params, resume_row=row)


def list_admin_areas(cc, state=None, district_level=None):
    """Used by the UI to fill state / district dropdowns (with offline India fallback)."""
    if cc == "IN":
        if not state:
            return list(INDIA_AREAS.keys())
        if state in INDIA_AREAS:
            return INDIA_AREAS[state]
    st_lvl, dist_lvl = osm.levels_for(cc)
    dist_lvl = int(district_level or dist_lvl)
    aid = osm.country_area_id(cc)
    states = osm.sub_areas(aid, st_lvl)
    if not state:
        return [s["name"] for s in states]
    s = osm.find_named(states, state)
    return [d["name"] for d in osm.sub_areas(s["area_id"], dist_lvl)] if s else []
