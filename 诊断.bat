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
echo [cwd] %CD%
echo.
where python
echo [PY] "%PY%"
"%PY%" -V
"%PY%" -c "import sys;print('[exe]',sys.executable)"
"%PY%" -c "import httpx;print('[httpx]',httpx.__version__)"
echo.
"%PY%" run.py check
echo.
echo [*] check finished.
pause
