@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title ClassScribe - remove old version files
echo ============================================================
echo  Removes files left over from the old ClassScribe version and build temp files.
echo  KEPT: data\lectures.db (all notes/text), data\audio (recordings),
echo        data\settings.json, models\, release\ClassScribe-win64.zip
echo ============================================================
powershell -NoProfile -Command "try { (Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8765/api/health -TimeoutSec 2) | Out-Null; exit 1 } catch { exit 0 }"
if errorlevel 1 (
    echo [!] ClassScribe is running. Please close it ^(and its caption bar^) first, then run this again.
    pause
    exit /b 1
)

rem 1) safety backup of the notes database
if not exist data\backup mkdir data\backup
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd-HHmm"') do set STAMP=%%d
copy /y data\lectures.db "data\backup\lectures-%STAMP%.db" >nul && echo [ok] notes backed up to data\backup\lectures-%STAMP%.db

rem 2) old-version leftovers
if exist data\app_window_profile rmdir /s /q data\app_window_profile && echo [ok] removed old app-window cache (old UI)
if exist frontend\js\audio.js del /q frontend\js\audio.js && echo [ok] removed frontend\js\audio.js (old browser recorder)
if exist __pycache__ rmdir /s /q __pycache__
if exist backend\__pycache__ rmdir /s /q backend\__pycache__
echo [ok] removed old compiled Python caches

rem 3) build temp files (the finished zip in release\ is kept)
if exist build rmdir /s /q build && echo [ok] removed build\
if exist dist rmdir /s /q dist && echo [ok] removed dist\

echo.
echo Done. Your notes are untouched. Start the new version with run.bat
pause
