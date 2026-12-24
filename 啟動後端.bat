@echo off
setlocal EnableExtensions
cd /d "%~dp0backend"

set "BACKEND=%~dp0backend"
set "PY=%BACKEND%\.venv\Scripts\python.exe"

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

if not exist "%PY%" (
  echo [1/3] Creating virtual environment...
  python -m venv "%BACKEND%\.venv"
  if errorlevel 1 (
    echo [ERROR] Failed to create venv.
    pause
    exit /b 1
  )
) else (
  echo [1/3] Found .venv, skip creation.
)

echo [2/3] Checking dependencies...
"%PY%" -c "import fastapi, uvicorn, youtube_transcript_api, yt_dlp, faster_whisper" >nul 2>nul
if errorlevel 1 (
  echo       Installing dependencies...
  "%PY%" -m pip install -r "%BACKEND%\requirements.txt"
  if errorlevel 1 (
    echo [ERROR] Dependency install failed.
    pause
    exit /b 1
  )
) else (
  echo       Dependencies OK.
)

echo.
echo [3/3] Starting backend: http://127.0.0.1:8000
echo       Health check:    http://127.0.0.1:8000/api/health
echo       Stop:            Press Ctrl+C
echo.

powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { $p = Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue; if ($p -and $p.ProcessName -like 'python*') { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue } }"

"%PY%" -m uvicorn main:app --host 127.0.0.1 --port 8000

echo.
echo [Backend stopped]
pause
