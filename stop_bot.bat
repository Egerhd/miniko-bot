@echo off
setlocal
cd /d "%~dp0"
if not exist "logs" mkdir "logs"
echo stop> "logs\stop.flag"
powershell -NoProfile -ExecutionPolicy Bypass -Command "$p='logs\bot.pid'; if (Test-Path $p) { $v=(Get-Content $p -ErrorAction SilentlyContinue | Select-Object -First 1); if ($v -match '^\d+$') { Stop-Process -Id ([int]$v) -Force -ErrorAction SilentlyContinue } }"
echo Miniko bot stopped.
ping -n 3 127.0.0.1 >nul
