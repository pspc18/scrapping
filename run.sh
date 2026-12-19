#!/usr/bin/env bash
set -euo pipefail
cd /var/www/scrapping.rusoft.in
export PLAYWRIGHT_BROWSERS_PATH=/var/www/scrapping.rusoft.in/.playwright
export PYTHONUNBUFFERED=1
exec /var/www/scrapping.rusoft.in/venv/bin/python /var/www/scrapping.rusoft.in/app.py
