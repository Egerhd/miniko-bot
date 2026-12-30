@echo off
setlocal
cd /d "%~dp0"
if not exist "logs" mkdir "logs"
if exist "logs\stop.flag" del /f /q "logs\stop.flag" >nul 2>&1
:loop
if exist "logs\stop.flag" goto :eof
".venv\Scripts\python.exe" app.py
set "RC=%ERRORLEVEL%"
if exist "logs\stop.flag" goto :eof
if "%RC%"=="0" goto :eof
ping -n 11 127.0.0.1 >nul
goto loop
