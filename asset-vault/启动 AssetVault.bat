@echo off
chcp 65001 >nul
title AssetVault
cd /d "%~dp0"
set "PY=D:\Python\Python311\python.exe"
if not exist "%PY%" set "PY=python"
echo AssetVault starting...
echo Data: %~dp0data
echo Browser will open automatically. Keep this window open; close it to stop.
echo.
"%PY%" server.py
echo.
echo [AssetVault exited] If there is an error above, please take a screenshot.
pause
