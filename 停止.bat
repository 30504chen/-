@echo off
setlocal EnableExtensions
echo Stopping YouTube Transcript Studio servers...
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8000,5500 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { $p = Get-Process -Id $_.OwningProcess -ErrorAction SilentlyContinue; if ($p -and $p.ProcessName -like 'python*') { Stop-Process -Id $p.Id -Force -ErrorAction SilentlyContinue; Write-Host ('Stopped ' + $p.ProcessName + ' PID ' + $p.Id) } }"
echo Done.
pause
