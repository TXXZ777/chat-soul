@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONPATH=%~dp0
set PYTHONIOENCODING=utf-8
cls
echo ============================================================
echo   HER on QQ  (OneBot: ws://127.0.0.1:3001)
echo ============================================================
echo.
echo   Needs NapCat running and logged in first.
echo   If NapCat cannot start, try: right-click - Run as administrator.
echo.
timeout /t 3 >nul
set "PY=python"
for /d %%d in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%d\python.exe" set "PY=%%d\python.exe"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
"%PY%" run.py qq
echo.
echo ============================================================
echo   Exited. The lines above are the reason.
echo ============================================================
pause