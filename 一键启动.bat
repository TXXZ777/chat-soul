@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONPATH=%~dp0
set PYTHONIOENCODING=utf-8
title HER launcher

REM Prefer project .venv or system Python 3.x over PATH python.
set "PY=python"
for /d %%d in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%d\python.exe" set "PY=%%d\python.exe"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"

REM Check whether OneBot port 3001 is already listening (external or running NapCat).
echo [NapCat] This launcher checks local port 3001. For a custom QQ_WS, use run.py qq.
netstat -ano | findstr ":3001" | findstr "LISTENING" >nul
if not errorlevel 1 (
    echo [NapCat] port 3001 already LISTENING - skipping NapCat startup.
    netstat -ano | findstr ":3001" | findstr "LISTENING"
    echo   ^(if this is NOT NapCat, check QQ_WS in .env^)
    goto :start_her
)

if not exist "%~dp0qq\napcat-dist\napcat.bat" (
    echo ============================================================
    echo   NapCat runtime not found at: qq\napcat-dist\napcat.bat
    echo ============================================================
    echo.
    echo   This repository does not bundle NapCat binaries.
    echo   To use QQ mode:
    echo     1. Put NapCat into qq\napcat-dist\  ^(see README.md^), OR
    echo     2. Start your own NapCat with OneBot 11 Forward WebSocket
    echo        ^(default ws://127.0.0.1:3001^), then run QQ mode again.
    echo.
    pause
    exit /b 1
)

echo [NapCat] starting...
start "NapCat" cmd /c "cd /d ""%~dp0qq\napcat-dist"" && napcat.bat"

REM Poll the OneBot port until NapCat finishes login and starts listening.
set "WAIT_MAX=180"
set /a WAITED=0
echo [NapCat] waiting for QQ login (up to %WAIT_MAX%s)...
:wait_login
netstat -ano | findstr ":3001" | findstr "LISTENING" >nul
if not errorlevel 1 goto :napcat_ready
if %WAITED% GEQ %WAIT_MAX% goto :napcat_timeout
timeout /t 2 >nul
set /a WAITED+=2
set /a SHOW=WAITED %% 20
if %SHOW%==0 echo   ... still waiting %WAIT_MAX%s (%WAITED%s elapsed)   QR: qq\napcat-dist\napcat\cache\qrcode.png
goto :wait_login

:napcat_timeout
echo [NapCat] %WAIT_MAX%s reached without detecting a listener on port 3001.
echo   Scan this file: %~dp0qq\napcat-dist\napcat\cache\qrcode.png
echo   HER starts anyway and keeps retrying - it connects once you scan.
goto :start_her

:napcat_ready
echo [NapCat] Port 3001 is listening. HER will connect to the configured QQ_WS.

:start_her
echo.
echo ============================================================
echo   Starting HER
echo ============================================================
echo.
"%PY%" run.py qq

echo.
echo ============================================================
echo   HER exited. The lines above are the reason.
echo ============================================================
pause
