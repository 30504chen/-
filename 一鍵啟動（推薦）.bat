@echo off
setlocal EnableExtensions
cd /d "%~dp0"

set "ROOT=%~dp0"
set "BACKEND=%ROOT%backend"
set "FRONTEND=%ROOT%frontend"
set "PY=%BACKEND%\.venv\Scripts\python.exe"
set "LOG=%BACKEND%\backend.log"

echo ==========================================
echo   YouTube Transcript Studio - One Click Start
echo ==========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python not found. Please install Python 3.10+ and enable "Add to PATH".
  pause
  exit /b 1
)

if not exist "%PY%" (
  echo [1/4] Creating virtual environment...
  python -m venv "%BACKEND%\.venv"
  if errorlevel 1 (
    echo [ERROR] Failed to create venv.
    pause
    exit /b 1
  )
) else (
  echo [1/4] Found .venv, skip creation.
)

echo [2/4] Checking backend dependencies...
"%PY%" -c "import fastapi, uvicorn, youtube_transcript_api, yt_dlp, faster_whisper" >nul 2>nul
if errorlevel 1 (
  echo       Installing backend dependencies...
  "%PY%" -m pip install -r "%BACKEND%\requirements.txt"
  if errorlevel 1 (
    echo [ERROR] Dependency install failed.
    pause
    exit /b 1
  )
) else (
  echo       Dependencies OK.
)

echo [3/4] Starting backend...
powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:8000/api/health' -TimeoutSec 2; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; exit 1"
if not errorlevel 1 (
  echo       Backend already running - reuse it.
) else (
  powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8000 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { $p = Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue; if ($p -and $p.ProcessName -like 'python*') { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue } }"
  if exist "%LOG%" del /q "%LOG%" >nul 2>nul
  start "TranscriptStudio-Backend-8000" cmd /k "cd /d "%BACKEND%" && "%PY%" -m uvicorn main:app --host 127.0.0.1 --port 8000 >> "%LOG%" 2>&1"
  echo       Waiting for backend to be ready...
  powershell -NoProfile -Command "for ($i = 0; $i -lt 40; $i++) { try { $r = Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:8000/api/health' -TimeoutSec 2; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; Start-Sleep -Milliseconds 500 }; exit 1"
  if errorlevel 1 (
    echo.
    echo [ERROR] Backend failed to start. Last log lines:
    if exist "%LOG%" powershell -NoProfile -Command "Get-Content -LiteralPath '%LOG%' -Tail 40"
    echo.
    echo Fix the error above, then run this file again.
    pause
    exit /b 1
  )
  echo       Backend is ready.
)

echo [4/4] Starting frontend...
powershell -NoProfile -Command "try { $r = Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:5500/' -TimeoutSec 2; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; exit 1"
if not errorlevel 1 (
  echo       Frontend already running - reuse it.
) else (
  start "TranscriptStudio-Frontend-5500" cmd /k "cd /d "%FRONTEND%" && "%PY%" -m http.server 5500"
  powershell -NoProfile -Command "for ($i = 0; $i -lt 20; $i++) { try { $r = Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:5500/' -TimeoutSec 2; if ($r.StatusCode -eq 200) { exit 0 } } catch {}; Start-Sleep -Milliseconds 500 }; exit 1"
  if errorlevel 1 (
    echo [ERROR] Frontend failed to start.
    pause
    exit /b 1
  )
  echo       Frontend is ready.
)

start "" "http://127.0.0.1:5500"

echo.
echo ==========================================
echo   Started and verified
echo   Frontend: http://127.0.0.1:5500
echo   Backend:  http://127.0.0.1:8000/api/health
echo.
echo   Backend log: %LOG%
echo   To stop: close the two server windows.
echo ==========================================
echo.
pause
