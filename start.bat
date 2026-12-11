@echo off
chcp 65001 >nul
title Link Downloader
cd /d "%~dp0"

python --version >nul 2>nul
if not errorlevel 1 goto havepython
py -3 --version >nul 2>nul
if not errorlevel 1 (
  set "PY=py -3"
  goto install
)
echo.
echo   [!] Python was not found on this computer.
echo.
echo       Install it from:  https://www.python.org/downloads/
echo       During setup, tick "Add python.exe to PATH", then run start.bat again.
echo.
pause
exit /b 1

:havepython
set "PY=python"

:install
echo.
echo   Checking requirements... (the first run can take a few minutes)
echo.
%PY% -m pip install -r requirements.txt
if errorlevel 1 (
  echo.
  echo   [!] Install failed. Check your internet connection, then run start.bat again.
  echo.
  pause
  exit /b 1
)

echo.
echo   Starting the server. Keep this window open while you use the site.
echo.
%PY% app.py

echo.
echo   Server stopped. Press any key to close this window.
pause >nul
