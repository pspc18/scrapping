@echo off
cd /d "%~dp0"
if not exist "data\server.pid" (
    echo Koi background PID file nahi mili (data\server.pid).
    exit /b 0
)
set /p SERVER_PID=<data\server.pid
if "%SERVER_PID%"=="" (
    del /q "data\server.pid" 2>nul
    exit /b 0
)
taskkill /PID %SERVER_PID% /F >nul 2>&1
if %errorlevel%==0 (
    echo Background server stopped (PID %SERVER_PID%).
) else (
    echo Process PID %SERVER_PID% already stopped.
)
del /q "data\server.pid" 2>nul
