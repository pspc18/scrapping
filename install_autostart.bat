@echo off
cd /d "%~dp0"
if not exist "venv\Scripts\pythonw.exe" (
    echo Run setup.bat first!
    pause
    exit /b 1
)
set "TASK_NAME=RusoftLeadsScraper"
set "CMD=\"%~dp0venv\Scripts\pythonw.exe\" \"%~dp0app.py\" --background"
schtasks /Create /TN "%TASK_NAME%" /TR "%CMD%" /SC ONLOGON /RL LIMITED /F
if %errorlevel%==0 (
    echo Auto-start enabled! Windows login par C:\leads silently background me start hoga.
    echo Abhi start karne ke liye start_background.bat chalayein.
) else (
    echo Task create nahi ho paya. Administrator ke roop me run karke try karein.
)
pause
