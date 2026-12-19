@echo off
cd /d "%~dp0"
if not exist "venv\Scripts\pythonw.exe" (
    echo Run setup.bat first!
    pause
    exit /b 1
)

powershell -NoProfile -Command "try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:5000/health' -UseBasicParsing -TimeoutSec 2; if ($r.StatusCode -eq 200) { exit 0 } } catch { exit 1 }"
if %errorlevel%==0 (
    echo Lead Scrapping background server pehle se chal raha hai: http://127.0.0.1:5000
    exit /b 0
)

start "" "%~dp0venv\Scripts\pythonw.exe" "%~dp0app.py" --background
powershell -NoProfile -Command "Start-Sleep -Seconds 3"
powershell -NoProfile -Command "try { $r = Invoke-WebRequest -Uri 'http://127.0.0.1:5000/health' -UseBasicParsing -TimeoutSec 3; Write-Host 'Started in background:' $r.Content } catch { Write-Host 'Starting... Check data\server.log if needed.' }"
