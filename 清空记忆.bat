@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0" || exit /b 5
set "PYTHONPATH=%~dp0"
set PYTHONIOENCODING=utf-8
REM Prefer project .venv or system Python 3.x over PATH python.
set "PY=python"
for /d %%d in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%d\python.exe" set "PY=%%d\python.exe"
if exist "%~dp0.venv\Scripts\python.exe" set "PY=%~dp0.venv\Scripts\python.exe"
cls
echo ============================================================
echo   Reset the current local conversation database
echo ============================================================
echo.
echo   This deletes: messages, facts, episodes, her opinion of you,
echo   relationship, style notes, schedule, journals and engine logs.
echo   Persona is kept. Saved QQ/Telegram bindings are cleared.
echo   Set the new account in .env or send the first private message
echo   from the account you want to bind if no account is preset.
echo   Backups and messages on third-party platforms are NOT deleted.
echo.
echo   Before running: close the bot window (only one process per token).
echo.
setlocal EnableDelayedExpansion
set "ans="
set /p "ans=Type YES and press Enter to continue: "
if /i not "!ans!"=="YES" (
    echo.
    echo cancelled. nothing was deleted.
    pause
    exit /b 7
)
endlocal
echo.
"%PY%" run.py reset
set "rc=%errorlevel%"
echo.
echo ============================================================
if "%rc%"=="0" echo   SUCCESS - current local memory reset.
if "%rc%"=="8" echo   PARTIAL - database reset, possible remnants. See details above.
if "%rc%"=="4" echo   NOT RUN - check persona files and database.
if "%rc%"=="6" echo   NOT RUN - instance lock unavailable.
if "%rc%"=="7" echo   NOT RUN - no eligible persistent database.
if not "%rc%"=="0" if not "%rc%"=="8" if not "%rc%"=="4" if not "%rc%"=="6" if not "%rc%"=="7" echo   FAILED - check errors above. Exit code %rc%.
echo ============================================================
pause >nul
exit /b %rc%
