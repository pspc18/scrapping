# Library Leads Finder

Worldwide self-study / seating library lead scraper with a web dashboard.
Data goes into MySQL database **`leads`** (user `root`, password `rootpassword` – change in `.env`).

Each lead has: **Firm name, WhatsApp number, phone, email, website, full address, area, city,
district, state, country, pincode, rating, map link**, plus your own status/notes.

## 1. Requirements (one time)
1. **Python 3.10+** – https://www.python.org/downloads/ (tick *"Add Python to PATH"*).
2. **MySQL 8** (or XAMPP/MariaDB) running on `localhost:3306` with root password `rootpassword`.
   The app creates the `leads` database and tables automatically.

## 2. Install & run
1. Double-click **`setup.bat`** (installs libraries into a `venv` folder).
2. Double-click **`run.bat`** – browser opens at **http://127.0.0.1:5000**.

## 3. Using it
- **Scrape new leads** tab → choose country (e.g. India) → state (e.g. Rajasthan) → optionally a district → *Start scraping*.
  States/districts load live from OpenStreetMap. Tick *"Whole world"* to scan every country (takes many hours).
- **Jobs** tab → live progress and log; you can stop a job any time.
- **Leads** tab → filter by Country → State → District → City, WhatsApp, status, search;
  click the green button to open a WhatsApp chat; export **Excel / CSV** of exactly what is filtered.
- Click ✏️ on a lead to set status (contacted / interested / converted) and notes.

## 4. Data sources
| Source | Cost | Notes |
|---|---|---|
| OpenStreetMap (Overpass API) | Free | Worldwide. Many small study libraries are not mapped or have no phone, so results are fewer. |
| Google Places API (New) | Paid after free monthly credit | Much better coverage + phone numbers. Put key in `.env` → `GOOGLE_PLACES_API_KEY=...`, restart. Enable "Places API (New)" in Google Cloud console. |
| Lead's own website | Free | App visits website to find `wa.me` WhatsApp links and email. |

Google Maps pages are **not** scraped directly (that breaks Google's terms and gets IP-blocked); the official API is used instead.

## 5. WhatsApp status
- **verified** – number found as a WhatsApp link (wa.me) on their website or in the map's WhatsApp tag.
- **probable** – a mobile number; most Indian mobiles use WhatsApp, but it is not guaranteed.
- **none** – only landline or no number.

## 6. Tips
- Start with one state to see results quickly, then expand.
- District admin level: India = 5, USA (county) = 6. If districts are not found for a country, try 5/6/7.
- Duplicate leads (same phone number from both sources) are merged automatically.
- Respect local laws (e.g. India DPDP Act, anti-spam rules) when messaging leads.

## Files
`app.py` web server · `jobs.py` scrape job runner · `db.py` MySQL schema · `scrapers/` OSM, Google, website crawler · `templates/index.html` dashboard · `.env` settings.
