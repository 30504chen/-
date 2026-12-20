@echo off
setlocal
cd /d "%~dp0"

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

REM ---- Backend setup ----
cd /d "%~dp0backend"
if not exist ".venv" (
  echo [1/4] Creating virtual environment...
  python -m venv .venv
  if errorlevel 1 (
    echo [ERROR] Failed to create venv.
    pause
    exit /b 1
  )
) else (
  echo [1/4] Found .venv, skip creation.
)

echo [2/4] Installing backend dependencies...
".venv\Scripts\python.exe" -m pip install --upgrade pip
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERROR] Dependency install failed.
  pause
  exit /b 1
)

echo [3/4] Starting backend (new window)...
start "TranscriptStudio-Backend-8000" cmd /k "cd /d ""%~dp0backend"" && "".venv\Scripts\python.exe"" -m uvicorn main:app --reload --host 127.0.0.1 --port 8000"

echo [4/4] Starting frontend static server and opening browser...
start "TranscriptStudio-Frontend-5500" cmd /k "cd /d ""%~dp0frontend"" && python -m http.server 5500"

timeout /t 2 >nul
start "" "http://127.0.0.1:5500"

echo.
echo ==========================================
echo   Started
echo   Frontend: http://127.0.0.1:5500
echo   Backend:  http://127.0.0.1:8000
echo.
echo   To stop: close the two server windows.
echo ==========================================
echo.
pause
