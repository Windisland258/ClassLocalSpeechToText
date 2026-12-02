@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title ClassScribe - clean up unused files
echo ============================================================
echo  Will DELETE (not needed by the current version):
echo    data\app_window_profile   old app-window browser cache
echo    build\  dist\             packaging temp folders
echo    models\medium, small, base, tiny, large-v3  speech models no longer used
echo    __pycache__, data\recovery leftovers
echo  KEEPS: notes (data\lectures.db), recordings (data\audio), settings,
echo         data\backup, models\large-v3-turbo,
echo         models\sensevoice-small, release\ (the zip for your friend)
echo ============================================================
powershell -NoProfile -Command "try { (Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8765/api/health -TimeoutSec 2) | Out-Null; exit 1 } catch { exit 0 }"
if errorlevel 1 (
    echo [!] ClassScribe is still running. Close the main window AND the caption bar ^(X^), then run this again.
    pause
    exit /b 1
)
choice /c YN /m "Delete the files listed above"
if errorlevel 2 exit /b 0

if not exist data\backup mkdir data\backup
for /f %%d in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd-HHmm"') do set STAMP=%%d
copy /y data\lectures.db "data\backup\lectures-%STAMP%.db" >nul && echo [ok] notes backed up: data\backup\lectures-%STAMP%.db

call :rm "data\app_window_profile"
call :rm "build"
call :rm "dist"
call :rm "models\medium"
call :rm "models\tiny"
call :rm "models\small"
call :rm "models\base"
call :rm "models\large-v3"
call :rm "__pycache__"
call :rm "backend\__pycache__"
if exist frontend\js\audio.js del /q frontend\js\audio.js
if exist data\recovery\*.jsonl if not exist data\recovery\active.json del /q data\recovery\*.jsonl

echo.
echo Done. Notes and recordings are untouched. Start ClassScribe with run.bat
pause
exit /b 0

:rm
if not exist "%~1" exit /b 0
rmdir /s /q "%~1" 2>nul
if exist "%~1" (echo [!] could not delete %~1 ^(still in use?^)) else (echo [ok] deleted %~1)
exit /b 0
