@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONPATH=%~dp0
set PYTHONIOENCODING=utf-8
REM Prefer project .venv or system Python 3.x over PATH python.
set "PY=python"
for /d %%d in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%d\python.exe" set "PY=%%d\python.exe"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
cls
echo ============================================================
echo   Erase ALL conversation memory (she stays the same person)
echo ============================================================
echo.
echo   This deletes: messages, facts, episodes, her opinion of you,
echo   relationship, style notes, schedule, life events.
echo   It does NOT change persona.json - she is still the same person.
echo.
echo   Before running: close the bot window (only one process per token).
echo.
set /p ans=Type YES and press Enter to continue: 
if /i not "%ans%"=="YES" (
    echo.
    echo cancelled. nothing was deleted.
    pause
    exit /b
)
echo.
"%PY%" run.py reset
echo.
echo ============================================================
echo   done. press any key to close.
echo ============================================================
pause >nul
