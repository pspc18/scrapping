@echo off
cd /d "%~dp0"
echo === Library Leads Finder : one-time setup ===
where python >nul 2>nul || (echo Python not found. Install Python 3.10+ from python.org and tick "Add to PATH". & pause & exit /b 1)
if not exist venv python -m venv venv
call venv\Scripts\activate
python -m pip install --upgrade pip
pip install -r requirements.txt
echo.
echo Setup done. Now double-click run.bat
pause
