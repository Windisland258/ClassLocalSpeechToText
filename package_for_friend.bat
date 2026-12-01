@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"
title ClassScribe - packaging for friend
if not exist release mkdir release
set CS_NOPAUSE=1
echo ============================================================
echo  ClassScribe: build + Japanese-environment test + copy to Desktop
echo  This takes 10-25 minutes. Progress log: release\build_log.txt
echo  Please do not close this window.
echo ============================================================
call build_release.bat --with-model small > release\build_log.txt 2>&1
if errorlevel 1 (
    echo BUILD FAILED >> release\build_log.txt
    echo [ERROR] Build failed. Opening the log...
    notepad release\build_log.txt
    exit /b 1
)
echo [ok] build finished, testing the package in a Japanese-named folder...
set "TESTWAV=%~dp0data\audio\f66a886a7d2d.wav"
powershell -NoProfile -ExecutionPolicy Bypass -File tools\ja_path_test.ps1 -Wav "%TESTWAV%" >> release\build_log.txt 2>&1
powershell -NoProfile -Command "$d=[Environment]::GetFolderPath('Desktop'); Copy-Item 'release\ClassScribe-win64.zip' (Join-Path $d 'ClassScribe-win64.zip') -Force; Write-Output ('COPIED TO ' + (Join-Path $d 'ClassScribe-win64.zip'))" >> release\build_log.txt 2>&1
echo ALL DONE >> release\build_log.txt
echo.
echo  Done! ClassScribe-win64.zip is on your Desktop.
powershell -NoProfile -Command "$d=[Environment]::GetFolderPath('Desktop'); Start-Process explorer.exe ('/select,' + (Join-Path $d 'ClassScribe-win64.zip'))"
timeout /t 15
