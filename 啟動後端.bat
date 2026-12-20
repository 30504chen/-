@echo off
setlocal
cd /d "%~dp0backend"

echo ==========================================
echo   YouTube Transcript Studio - Backend
echo ==========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found. Please install Python 3.10+ and enable "Add to PATH".
  pause
  exit /b 1
)

if not exist ".venv" (
  echo [1/3] Creating virtual environment...
  python -m venv .venv
  if errorlevel 1 (
    echo [ERROR] Failed to create venv.
    pause
    exit /b 1
  )
) else (
  echo [1/3] Found .venv, skip creation.
)

echo [2/3] Installing dependencies...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERROR] Dependency install failed.
  pause
  exit /b 1
)

echo.
echo [3/3] Starting backend: http://127.0.0.1:8000
echo       Health check:    http://127.0.0.1:8000/api/health
echo       Stop:            Press Ctrl+C
echo.
".venv\Scripts\python.exe" -m uvicorn main:app --reload --host 127.0.0.1 --port 8000

echo.
echo [Backend stopped]
pause
